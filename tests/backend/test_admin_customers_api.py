"""Admin customer management end to end on SQLite (design gate #96 v3 §7).

事务在 MySQL 上的原子性与真实触发器在 test_customer_service.py；这里测接口契约：
鉴权、字段白名单、校验边界、分页、租户隔离、金额格式，以及日志里没有个人数据。

访问令牌直接用 `issue_access_token` 签：ADMIN 走完 2FA 才拿得到它，那条路径在
test_auth_api.py，这里只关心拿着令牌之后的事。
"""

from __future__ import annotations

import base64
import datetime as dt
import io
import json
import logging
import os
import uuid
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select, text, update
from sqlalchemy.pool import StaticPool

from app.ai_api.models import AiClientKey, AiClientKeyStatus
from app.core.config import Settings
from app.core.database import create_session_factory
from app.core.logging import JsonFormatter
from app.core.tokens import issue_access_token, issue_pending_2fa_token
from app.main import create_app
from app.models.ai_catalog import (
    AiModel,
    AiModelAlias,
    AiProvider,
    PayloadShape,
    QuantityKind,
    UsageMeterComponent,
    UsageMeterType,
)
from app.models.auth import AuditAction, AuditLog, DomainOutbox, User, UserRole, UserStatus
from app.models.base import Base
from app.models.fx_rates import FxFetchAttempt, FxRateSourceType, FxRateStatus, FxRateVersion
from app.models.integration import IntegrationCredential, ProjectWebhookSecret
from app.models.pricing_rules import (
    PricingRule,
    PricingRuleComponent,
    PricingRuleStatus,
    PricingScope,
    PricingStrategy,
)
from app.models.provider_prices import (
    PriceSourceType,
    PriceVersionStatus,
    ProviderPriceComponent,
    ProviderPriceVersion,
)
from app.models.subscriptions import ProjectSubscription, SubscriptionStatus
from app.models.tenancy import AccountStatus, IntegrationStatus, Project, Tenant
from app.models.wallet import Wallet, WalletTransaction
from app.repositories.integration_access import insert_credential
from app.repositories.webhook_signing import insert_pending
from app.services.auth import utc_now

ADMIN_PREFIX = "/api/v1/admin"
CUSTOMERS = f"{ADMIN_PREFIX}/customers"

# 响应字段白名单（设计 §2）。断言「恰好等于」：多一个键（内部 id、阈值、成本）就红。
CUSTOMER_FIELDS = {
    "id",
    "company_name",
    "contact_name",
    "email",
    "phone",
    "billing_status",
    "billing_mode",
    "ai_service_enabled",
    # AIH-TASK-020（设计闸门 #136 v2 §2「客户对象」）。
    "account_status",
    "status_version",
    "created_at",
    "updated_at",
}
# `allowance_projects`：设计闸门 #952 v9 §2.4（AIH-TASK-321），只在详情里，每项恰好两个键。
DETAIL_FIELDS = CUSTOMER_FIELDS | {"wallet", "allowance_projects"}
WALLET_FIELDS = {"currency", "balance", "version"}
ALLOWANCE_PROJECT_FIELDS = {"project_id", "name"}
PROJECT_FIELDS = {
    "id",
    "name",
    "description",
    # AIH-TASK-050（设计闸门 #241 v6 §2「接口」）：只有布尔，没有地址本身。
    "integration_status",
    "status_webhook_configured",
    "created_at",
    "updated_at",
}
PAGE_FIELDS = {"items", "page", "page_size", "total"}
ENVELOPE_FIELDS = {"success", "data", "error", "request_id"}

# 设计 §2 的五个接口，加 AIH-TASK-009 的编辑客户、AIH-TASK-011 的调账、AIH-TASK-012 的
# 五个集成凭据接口、AIH-TASK-019 的四个出站 webhook 签名密钥接口、AIH-TASK-020 的改账户状态、
# AIH-TASK-022 的审计日志查询、AIH-TASK-025 的十五个 AI 目录接口、AIH-TASK-026 的七个供应商价格
# 接口、AIH-TASK-027 的七个定价规则接口、AIH-TASK-041 的八个汇率接口、AIH-TASK-031 的试算接口、
# AIH-TASK-213 的关户检查与关户。
CREDENTIALS_ROUTE = "/api/v1/admin/customers/{customer_id}/projects/{project_id}/credentials"
WEBHOOK_SECRETS_ROUTE = (
    "/api/v1/admin/customers/{customer_id}/projects/{project_id}/webhook-secrets"
)
METER_TYPES_ROUTE = "/api/v1/admin/usage-meter-types"
PROVIDERS_ROUTE = "/api/v1/admin/ai-providers"
PROVIDER_ROUTE = PROVIDERS_ROUTE + "/{provider_id}"
MODELS_ROUTE = PROVIDER_ROUTE + "/models"
ALIASES_ROUTE = PROVIDER_ROUTE + "/model-aliases"
PRICES_ROUTE = "/api/v1/admin/provider-prices"
PRICE_ROUTE = PRICES_ROUTE + "/{price_version_id}"
RULES_ROUTE = "/api/v1/admin/pricing-rules"
RULE_ROUTE = RULES_ROUTE + "/{rule_id}"
FX_RATES_ROUTE = "/api/v1/admin/fx-rates"
FX_RATE_ROUTE = FX_RATES_ROUTE + "/{fx_rate_id}"
PRICING_PREVIEW_ROUTE = "/api/v1/admin/pricing-preview"
USAGE_EVENTS_ROUTE = "/api/v1/admin/usage-events"
USAGE_ANALYTICS_ROUTE = "/api/v1/admin/usage-analytics"
USAGE_ANALYTICS_EXPORT_ROUTE = USAGE_ANALYTICS_ROUTE + "/export"
AI_ACCESS_ROUTE = "/api/v1/admin/customers/{customer_id}/projects/{project_id}/ai-access"
# AIH-TASK-050 的三个接口（设计闸门 #241 v6 §2「接口」）。
PROJECT_ROUTE = "/api/v1/admin/customers/{customer_id}/projects/{project_id}"
INTEGRATION_STATUS_ROUTE = PROJECT_ROUTE + "/integration-status"
STATUS_WEBHOOK_ROUTE = PROJECT_ROUTE + "/status-webhook"
# AIH-TASK-094 的六个门户账号接口（设计闸门 #368 v12 §2「API」管理端）。
PORTAL_ACCOUNT_ROUTE = "/api/v1/admin/customers/{customer_id}/portal-account"
PAYMENTS_ROUTE = "/api/v1/admin/payments"
PAYMENT_SETTINGS_ROUTE = "/api/v1/admin/payment-settings"
# AIH-TASK-245 的供应商成本对账（设计闸门 #755 v1 §2「管理端接口」）。
PROVIDER_COSTS_ROUTE = "/api/v1/admin/provider-cost-reconciliations"
PROVIDER_COST_MONTHS_ROUTE = PROVIDER_COSTS_ROUTE + "/months"
# AIH-TASK-256 的 Rebill（设计闸门 #830 v12 §2「管理端接口」）。
REBILLS_ROUTE = "/api/v1/admin/rebills"
# AIH-TASK-322 的项目订阅（设计闸门 #952 v9 §2.5）。
SUBSCRIPTION_ROUTE = PROJECT_ROUTE + "/subscription"
EXPECTED_ADMIN_ROUTES = {
    ("POST", "/api/v1/admin/customers"),
    ("GET", "/api/v1/admin/customers"),
    ("GET", "/api/v1/admin/customers/{customer_id}"),
    ("PATCH", "/api/v1/admin/customers/{customer_id}"),
    ("POST", "/api/v1/admin/customers/{customer_id}/projects"),
    ("GET", "/api/v1/admin/customers/{customer_id}/projects"),
    ("POST", "/api/v1/admin/customers/{customer_id}/wallet/adjustments"),
    # AIH-TASK-084 的钱包流水（设计闸门 #351 v2 §2「接口」）。
    ("GET", "/api/v1/admin/customers/{customer_id}/wallet/transactions"),
    ("POST", CREDENTIALS_ROUTE),
    ("GET", CREDENTIALS_ROUTE),
    ("POST", CREDENTIALS_ROUTE + "/{api_key}/rotate"),
    ("POST", CREDENTIALS_ROUTE + "/{api_key}/versions/{key_version}/revoke"),
    ("POST", CREDENTIALS_ROUTE + "/{api_key}/revoke"),
    ("POST", WEBHOOK_SECRETS_ROUTE),
    ("GET", WEBHOOK_SECRETS_ROUTE),
    ("POST", WEBHOOK_SECRETS_ROUTE + "/{key_version}/activate"),
    ("POST", WEBHOOK_SECRETS_ROUTE + "/{key_version}/retire"),
    ("POST", "/api/v1/admin/customers/{customer_id}/account-status"),
    ("POST", "/api/v1/admin/customers/{customer_id}/internal-metering"),
    # AIH-TASK-213 的关户检查与关户（设计闸门 #707 v4 §2「接口」）。
    ("GET", "/api/v1/admin/customers/{customer_id}/closure-check"),
    ("POST", "/api/v1/admin/customers/{customer_id}/close"),
    # AIH-TASK-109 的低余额阈值（设计闸门 #433 v2 §2「接口一」「接口二」）。
    ("GET", "/api/v1/admin/customers/{customer_id}/low-balance-threshold"),
    ("PUT", "/api/v1/admin/customers/{customer_id}/low-balance-threshold"),
    ("GET", "/api/v1/admin/audit-logs"),
    ("GET", METER_TYPES_ROUTE),
    ("POST", METER_TYPES_ROUTE),
    ("GET", METER_TYPES_ROUTE + "/{meter_type_id}"),
    ("PATCH", METER_TYPES_ROUTE + "/{meter_type_id}"),
    ("GET", PROVIDERS_ROUTE),
    ("POST", PROVIDERS_ROUTE),
    ("GET", PROVIDER_ROUTE),
    ("PATCH", PROVIDER_ROUTE),
    ("GET", MODELS_ROUTE),
    ("POST", MODELS_ROUTE),
    ("GET", MODELS_ROUTE + "/{model_id}"),
    ("PATCH", MODELS_ROUTE + "/{model_id}"),
    ("GET", ALIASES_ROUTE),
    ("POST", ALIASES_ROUTE),
    ("POST", ALIASES_ROUTE + "/{alias_id}/retire"),
    ("GET", PRICES_ROUTE),
    ("POST", PRICES_ROUTE),
    ("GET", PRICE_ROUTE),
    ("PATCH", PRICE_ROUTE),
    ("POST", PRICE_ROUTE + "/publish"),
    ("POST", PRICE_ROUTE + "/retire"),
    ("POST", PRICE_ROUTE + "/discard"),
    ("GET", RULES_ROUTE),
    ("POST", RULES_ROUTE),
    ("GET", RULE_ROUTE),
    ("PATCH", RULE_ROUTE),
    ("POST", RULE_ROUTE + "/publish"),
    ("POST", RULE_ROUTE + "/retire"),
    ("POST", RULE_ROUTE + "/discard"),
    ("GET", FX_RATES_ROUTE),
    ("POST", FX_RATES_ROUTE),
    ("GET", FX_RATES_ROUTE + "/fetch-attempts"),
    ("GET", FX_RATE_ROUTE),
    ("PATCH", FX_RATE_ROUTE),
    ("POST", FX_RATE_ROUTE + "/publish"),
    ("POST", FX_RATE_ROUTE + "/retire"),
    ("POST", FX_RATE_ROUTE + "/discard"),
    ("POST", PRICING_PREVIEW_ROUTE),
    ("POST", USAGE_EVENTS_ROUTE + "/requeue"),
    ("POST", USAGE_EVENTS_ROUTE + "/{usage_event_id}/requeue"),
    ("GET", USAGE_EVENTS_ROUTE),
    ("GET", USAGE_EVENTS_ROUTE + "/{usage_event_id}"),
    ("GET", USAGE_ANALYTICS_ROUTE),
    # AIH-TASK-223 的管理端用量分析导出（设计闸门 #709 v2 §2「接口二」）。
    ("GET", USAGE_ANALYTICS_EXPORT_ROUTE),
    ("GET", AI_ACCESS_ROUTE),
    ("POST", AI_ACCESS_ROUTE + "/client-keys"),
    ("POST", AI_ACCESS_ROUTE + "/client-keys/{client_id}/revoke"),
    ("POST", INTEGRATION_STATUS_ROUTE),
    ("PUT", STATUS_WEBHOOK_ROUTE),
    ("GET", STATUS_WEBHOOK_ROUTE),
    ("GET", PORTAL_ACCOUNT_ROUTE),
    ("POST", PORTAL_ACCOUNT_ROUTE),
    ("POST", PORTAL_ACCOUNT_ROUTE + "/resend-invitation"),
    ("POST", PORTAL_ACCOUNT_ROUTE + "/disable"),
    ("POST", PORTAL_ACCOUNT_ROUTE + "/enable"),
    ("POST", PORTAL_ACCOUNT_ROUTE + "/reset-2fa"),
    # AIH-TASK-134 的钱包核对只读接口（设计闸门 #474 v13 §2「管理端接口」）。
    ("GET", "/api/v1/admin/wallet-reconciliation/runs"),
    ("GET", "/api/v1/admin/wallet-reconciliation/runs/{run_id}/findings"),
    # AIH-TASK-159 的月度对账单（设计闸门 #565 v6 §2「管理端接口」）。
    ("GET", "/api/v1/admin/statements"),
    ("GET", "/api/v1/admin/statements/{statement_id}"),
    ("POST", "/api/v1/admin/customers/{customer_id}/statements/generate"),
    # AIH-TASK-217 的管理端对账单 PDF 下载（设计闸门 #708 v3 §2「管理端接口」）。
    ("GET", "/api/v1/admin/statements/{statement_id}/download"),
    # AIH-TASK-183 的管理端支付（设计闸门 #585 v3 §2「管理端接口」）。
    ("GET", PAYMENTS_ROUTE),
    ("GET", PAYMENTS_ROUTE + "/{payment_id}"),
    ("POST", PAYMENTS_ROUTE + "/{payment_id}/resolve"),
    # AIH-TASK-203 的管理端收据下载（设计闸门 #589 v2 §2「管理端接口」）。
    ("GET", "/api/v1/admin/receipts/{receipt_id}/download"),
    # AIH-TASK-191 的管理端支付设置（设计闸门 #587 v3 §2「管理端接口」）。
    ("GET", PAYMENT_SETTINGS_ROUTE),
    ("PUT", PAYMENT_SETTINGS_ROUTE),
    # AIH-TASK-245 的供应商成本对账（设计闸门 #755 v1 §2「管理端接口」）。
    ("GET", PROVIDER_COST_MONTHS_ROUTE),
    ("POST", PROVIDER_COSTS_ROUTE + "/preview"),
    ("POST", PROVIDER_COSTS_ROUTE),
    ("GET", PROVIDER_COSTS_ROUTE + "/{reconciliation_id}"),
    # AIH-TASK-256 的 Rebill（设计闸门 #830 v12 §2「管理端接口」）。
    ("POST", REBILLS_ROUTE + "/preview"),
    ("POST", REBILLS_ROUTE),
    ("GET", REBILLS_ROUTE),
    ("GET", REBILLS_ROUTE + "/{rebill_id}"),
    # AIH-TASK-322 的项目订阅（设计闸门 #952 v9 §2.5）。
    ("POST", SUBSCRIPTION_ROUTE),
    ("PATCH", SUBSCRIPTION_ROUTE),
    ("POST", SUBSCRIPTION_ROUTE + "/cancel"),
    ("POST", SUBSCRIPTION_ROUTE + "/resume"),
    ("GET", SUBSCRIPTION_ROUTE),
}

# AI 目录的鉴权用例预先插入的行共用这个 public_id（全零占位值；各表的 public_id 各自唯一）。
PROBE_CATALOG_ID = "00000000-0000-4000-8000-000000000000"

# 鉴权用例给写接口的合法请求体：体不合法的话 FastAPI 在处理函数之前就回 422，
# 那条用例就测不到 `require_admin` 了。
VALID_BODIES = {
    ("POST", "/api/v1/admin/customers"): {"company_name": "Probe", "email": "probe@example.com"},
    ("PATCH", "/api/v1/admin/customers/{customer_id}"): {"company_name": "Renamed"},
    ("POST", "/api/v1/admin/customers/{customer_id}/projects"): {"name": "Probe"},
    ("POST", "/api/v1/admin/customers/{customer_id}/wallet/adjustments"): {
        "transaction_type": "ADJUSTMENT_CREDIT",
        "amount": "20",
        "reason": "Probe",
        "idempotency_key": "00000000-0000-4000-8000-000000000000",
    },
    ("POST", CREDENTIALS_ROUTE): {},
    ("POST", CREDENTIALS_ROUTE + "/{api_key}/rotate"): {"current_key_version": 1},
    ("POST", CREDENTIALS_ROUTE + "/{api_key}/versions/{key_version}/revoke"): {"reason": "Probe"},
    ("POST", CREDENTIALS_ROUTE + "/{api_key}/revoke"): {"reason": "Probe"},
    ("POST", WEBHOOK_SECRETS_ROUTE): {},
    ("POST", WEBHOOK_SECRETS_ROUTE + "/{key_version}/activate"): {},
    ("POST", WEBHOOK_SECRETS_ROUTE + "/{key_version}/retire"): {"reason": "Probe"},
    # 新客户是 ENABLED：漏了鉴权的处理函数会真的把它停用，而不是碰巧「没变化」。
    ("POST", "/api/v1/admin/customers/{customer_id}/account-status"): {
        "account_status": "DISABLED",
        "reason": "Probe",
    },
    ("POST", "/api/v1/admin/customers/{customer_id}/internal-metering"): {
        "reason": "Probe",
    },
    # 关户（AIH-TASK-213）：请求体合法，保证 422 不会先于 401 / 403 出现；新客户是 ENABLED，
    # 漏了鉴权的处理函数会走到 409，同样过不了 401 / 403。
    ("POST", "/api/v1/admin/customers/{customer_id}/close"): {"reason": "Probe"},
    # 新客户的阈值是 NULL：漏了鉴权的处理函数会真的把它改成 50。
    ("PUT", "/api/v1/admin/customers/{customer_id}/low-balance-threshold"): {
        "low_balance_threshold": "50.00",
    },
    # AI 目录（AIH-TASK-025）：预置的行都是 ACTIVE、别名段未截断，所以漏了鉴权的 PATCH 与
    # 撤销会真的改它们，建与映射会真的多出行。
    ("POST", METER_TYPES_ROUTE): {
        "code": "PROBE_UNIT",
        "display_name": "Probe",
        "unit": "UNIT",
        "quantity_kind": "DECIMAL",
        "component_code": "PROBE_UNIT",
    },
    ("PATCH", METER_TYPES_ROUTE + "/{meter_type_id}"): {"status": "RETIRED"},
    ("POST", PROVIDERS_ROUTE): {"code": "probe-new", "display_name": "Probe"},
    ("PATCH", PROVIDER_ROUTE): {"status": "RETIRED"},
    ("POST", MODELS_ROUTE): {"code": "probe-model-new", "display_name": "Probe"},
    ("PATCH", MODELS_ROUTE + "/{model_id}"): {"status": "RETIRED"},
    ("POST", ALIASES_ROUTE): {"alias": "probe-alias-new", "model_id": PROBE_CATALOG_ID},
    ("POST", ALIASES_ROUTE + "/{alias_id}/retire"): {},
    # 供应商价格（AIH-TASK-026）：预置的是一份完整的草稿（分量是预置的 PROBE），所以漏了鉴权的
    # 建、改、发布、丢弃会真的多出行或改掉它；退役一份草稿本应 409，漏了鉴权同样过不了 401 / 403。
    ("POST", PRICES_ROUTE): {
        "provider_id": PROBE_CATALOG_ID,
        "model_id": PROBE_CATALOG_ID,
        "source_currency": "USD",
        "source_reference": "Probe",
        "components": [{"component_code": "PROBE", "unit_quantity": "1", "rate_amount": "1"}],
    },
    ("PATCH", PRICE_ROUTE): {"source_reference": "Renamed"},
    ("POST", PRICE_ROUTE + "/publish"): {},
    ("POST", PRICE_ROUTE + "/retire"): {"reason": "Probe"},
    ("POST", PRICE_ROUTE + "/discard"): {},
    # 定价规则（AIH-TASK-027）：预置的是一份完整的 FIXED_RATE 草稿（分量是预置的 PROBE），
    # 漏了鉴权的建、改、发布、丢弃会真的多出行或改掉它；停用草稿本应 409，同样过不了 401 / 403。
    ("POST", RULES_ROUTE): {
        "priority_scope": "GLOBAL_PROVIDER_MODEL",
        "provider_id": PROBE_CATALOG_ID,
        "model_id": PROBE_CATALOG_ID,
        "strategy": "FIXED_RATE",
        "components": [{"component_code": "PROBE", "unit_quantity": "1", "rate_amount": "1"}],
    },
    ("PATCH", RULE_ROUTE): {"strategy": "MARKUP", "markup_multiplier": "2"},
    ("POST", RULE_ROUTE + "/publish"): {},
    ("POST", RULE_ROUTE + "/retire"): {"reason": "Probe"},
    ("POST", RULE_ROUTE + "/discard"): {},
    # 汇率（AIH-TASK-041）：预置的是一份手工草稿，漏了鉴权的建、改、发布、丢弃会真的多出行或
    # 改掉它；退役一份草稿本应 409，同样过不了 401 / 403。汇率是明显的虚构值。
    ("POST", FX_RATES_ROUTE): {
        "base_currency": "EUR",
        "rate": "1.2345678901",
        "observed_at": "2026-09-29T04:00:00Z",
        "source_reference": "Probe",
    },
    ("PATCH", FX_RATE_ROUTE): {"source_reference": "Renamed"},
    ("POST", FX_RATE_ROUTE + "/publish"): {},
    ("POST", FX_RATE_ROUTE + "/retire"): {"reason": "Probe"},
    ("POST", FX_RATE_ROUTE + "/discard"): {},
    # 试算（AIH-TASK-031）：只读，漏了鉴权也不会写库；请求体用预置的目录（PROBE 类型是 QUANTITY、
    # 单位 UNIT），保证 422 不会先于 401 / 403 出现。客户 id 是全零占位值。
    ("POST", PRICING_PREVIEW_ROUTE): {
        "customer_id": PROBE_CATALOG_ID,
        "provider": "probe",
        "model": "probe-model",
        "usage_type": "PROBE",
        "quantity": "1",
        "unit": "UNIT",
        "occurred_at": "2026-09-29T04:00:00Z",
    },
    # 重新入队（AIH-TASK-032）：库里没有用量事件，漏了鉴权的处理函数会走到 404 或空的批量，
    # 都过不了 401 / 403；请求体合法，保证 422 不会先出现。事件 id 是全零占位值。
    ("POST", USAGE_EVENTS_ROUTE + "/requeue"): {"status": "PRICING_ERROR", "reason": "Probe"},
    ("POST", USAGE_EVENTS_ROUTE + "/{usage_event_id}/requeue"): {"reason": "Probe"},
    ("POST", AI_ACCESS_ROUTE + "/client-keys"): None,
    ("POST", AI_ACCESS_ROUTE + "/client-keys/{client_id}/revoke"): None,
    # 项目集成状态与地址（AIH-TASK-050）：新项目是 ENABLED、没有地址，漏了鉴权的处理函数会
    # 真的把它停用、真的设上地址，而不是碰巧「没变化」。地址是虚构的。
    ("POST", INTEGRATION_STATUS_ROUTE): {"integration_status": "DISABLED", "reason": "Probe"},
    ("PUT", STATUS_WEBHOOK_ROUTE): {"url": "https://hooks.example.com/probe"},
    # 门户账号（AIH-TASK-094）：客户是真实的、还没有门户账号，
    # 漏了鉴权的开通会真的建出账号并写 outbox 与审计；
    # 其余几个会走到 404 `PORTAL_ACCOUNT_NOT_FOUND`，同样过不了 401 / 403。
    ("POST", PORTAL_ACCOUNT_ROUTE): {"email": "portal-probe@example.com"},
    ("POST", PORTAL_ACCOUNT_ROUTE + "/resend-invitation"): {},
    ("POST", PORTAL_ACCOUNT_ROUTE + "/reset-2fa"): {"reason": "Probe"},
    # 管理端支付（AIH-TASK-183）：库里没有支付，漏了鉴权的处理函数会走到 404
    # `PAYMENT_NOT_FOUND`，过不了 401 / 403；请求体合法，保证 422 不会先出现。
    ("POST", PAYMENTS_ROUTE + "/{payment_id}/resolve"): {"action": "CLOSE", "reason": "Probe"},
    # 管理端支付设置（AIH-TASK-191）：这里的库没有设置行，漏了鉴权的处理函数会走到 503
    # `PAYMENTS_MISCONFIGURED`，过不了 401 / 403；请求体合法，保证 422 不会先出现。
    ("PUT", PAYMENT_SETTINGS_ROUTE): {
        "min_amount": "10.00",
        "max_amount": None,
        "recovery_buffer": "10.00",
        "preset_amounts": ["50.00", "100.00"],
        "reuse_window_seconds": 60,
        "pending_timeout_seconds": 3600,
        "version": 1,
    },
    # 供应商成本对账（AIH-TASK-245）：请求体合法，保证 422 不会先于 401 / 403 出现；漏了鉴权的
    # 处理函数会走到 404 `AI_PROVIDER_NOT_FOUND` 或 `RECONCILIATION_MONTH_INVALID`，过不了
    # 401 / 403。金额是明显的虚构值。
    ("POST", PROVIDER_COSTS_ROUTE + "/preview"): {
        "provider_code": "probe",
        "billing_month": "2026-12",
        "source_currency": "USD",
        "source_total": "1.00",
        "source_document_reference": "Probe",
    },
    ("POST", PROVIDER_COSTS_ROUTE): {
        "provider_code": "probe",
        "billing_month": "2026-12",
        "source_currency": "USD",
        "source_total": "1.00",
        "source_document_reference": "Probe",
        "expected_event_count": 0,
        "expected_estimated_source_cost": "0",
    },
    # Rebill（AIH-TASK-256）：请求体合法，保证 422 不会先于 401 / 403 出现；客户与事件是全零
    # 占位值，漏了鉴权的处理函数会走到 404 `CUSTOMER_NOT_FOUND`，过不了 401 / 403。
    ("POST", REBILLS_ROUTE + "/preview"): {
        "customer_id": PROBE_CATALOG_ID,
        "selection": {"usage_event_ids": [PROBE_CATALOG_ID]},
    },
    ("POST", REBILLS_ROUTE): {
        "customer_id": PROBE_CATALOG_ID,
        "selection": {"usage_event_ids": [PROBE_CATALOG_ID]},
        "preview_token": "0" * 64,
        "reason": "Probe",
        "idempotency_key": "00000000-0000-4000-8000-000000000000",
    },
    # 项目订阅（AIH-TASK-322）：请求体合法，保证 422 不会先于 401 / 403 出现。客户与项目是真实的、
    # 启用的；月费 0 不看余额，漏了鉴权的开通会真的建出订阅并写审计与出站事件。其余三个写接口会
    # 走到 404 `SUBSCRIPTION_NOT_FOUND`，同样过不了 401 / 403。
    ("POST", SUBSCRIPTION_ROUTE): {
        "monthly_fee": "0",
        "allowance_amount": "10",
        "reason": "Probe",
        "idempotency_key": "00000000-0000-4000-8000-000000000000",
    },
    ("PATCH", SUBSCRIPTION_ROUTE): {"monthly_fee": "1", "reason": "Probe"},
    ("POST", SUBSCRIPTION_ROUTE + "/cancel"): {"reason": "Probe"},
    ("POST", SUBSCRIPTION_ROUTE + "/resume"): {"reason": "Probe"},
}

# 鉴权用例预先插入的凭据行（全零占位值：它只用来填路径，从不参与签名）。
PROBE_API_KEY = "ak_" + "0" * 32
PROBE_AI_CLIENT_ID = "aic_" + "0" * 32


HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE"}


def admin_routes(application: FastAPI) -> set[tuple[str, str]]:
    """Every (method, path) the app serves under the admin prefix.

    两条来源取并集。⚠️ 本仓库的 FastAPI 延迟挂载子路由，`app.routes` 顶层只有
    `_IncludedRouter` 壳子（见 test_password_reset_link.py），所以逐层往里找；
    OpenAPI 文档是另一条来源，但它看不见 `include_in_schema=False` 的路由。
    两条都落空时，下面「恰好是这几个」那条用例会红。
    """
    found = {
        (method.upper(), path)
        for path, operations in application.openapi()["paths"].items()
        if path.startswith(ADMIN_PREFIX)
        for method in operations
        if method.upper() in HTTP_METHODS
    }
    for route in _walk(application.routes, set()):
        if isinstance(route, APIRoute) and route.path.startswith(ADMIN_PREFIX):
            found |= {(method, route.path) for method in route.methods}
    return found


def _walk(routes, seen: set[int]):
    for route in routes:
        if id(route) in seen:
            continue
        seen.add(id(route))
        yield route
        # Mount、Router 与延迟挂载的子路由都把下一层放在 `routes` 或 `router.routes` 上。
        children = getattr(route, "routes", None)
        if children is None:
            children = getattr(getattr(route, "router", None), "routes", None)
        if children:
            yield from _walk(children, seen)


# ⚠️ 从 `create_app()` 建出的应用里枚举，不手写清单：新增的管理端接口会自动进下面的
# 鉴权用例，漏调 `require_admin` 就红（设计 §7、§9）。
ADMIN_ROUTES = sorted(admin_routes(create_app(Settings(database_url="", jwt_secret_file=""))))
ROUTE_IDS = [f"{method} {path}" for method, path in ADMIN_ROUTES]


# --- 夹具与帮手 -----------------------------------------------------------------


def settings_for(tmp_path, database_url: str = "") -> Settings:
    key = tmp_path / "jwt.key"
    key.write_text("a-test-signing-key-that-is-long-enough", encoding="utf-8")
    # 主密钥也配上：漏了鉴权的建凭据 / 轮换处理函数会真的成功，而不是碰巧 503。
    master = tmp_path / "master.key"
    master.write_text(f"1:{base64.b64encode(os.urandom(32)).decode()}\n", encoding="utf-8")
    return Settings(
        jwt_secret_file=str(key), master_key_file=str(master), database_url=database_url
    )


@pytest.fixture
def app(tmp_path):
    application = create_app(settings_for(tmp_path))
    # StaticPool：TestClient 在线程池里跑同步端点，内存库必须所有连接共用一个
    # （理由见 test_auth_api.py 的 in_memory_engine）。
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    application.state.engine = engine
    application.state.session_factory = create_session_factory(engine)
    yield application
    engine.dispose()


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app)


def make_user(
    application: FastAPI,
    *,
    role: UserRole = UserRole.ADMIN,
    status: UserStatus = UserStatus.ACTIVE,
) -> int:
    now = utc_now()
    with application.state.session_factory() as session:
        user = User(
            email=f"{uuid.uuid4().hex}@example.com",
            password_hash="not-a-real-hash",
            role=role,
            status=status,
            created_at=now,
            updated_at=now,
        )
        session.add(user)
        session.commit()
        return int(user.id)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def token_for(application: FastAPI, user_id: int, role: str = "ADMIN") -> dict[str, str]:
    """A signed access token. `role` is only the claim; the server reads the db."""
    token = issue_access_token(
        application.state.settings,
        user_id=user_id,
        role=role,
        session_id=uuid.uuid4().hex,
        now=utc_now(),
    )
    return bearer(token)


@pytest.fixture
def admin_id(app) -> int:
    return make_user(app)


@pytest.fixture
def admin(app, admin_id) -> dict[str, str]:
    return token_for(app, admin_id)


def customer_headers(application: FastAPI) -> dict[str, str]:
    return token_for(application, make_user(application, role=UserRole.CUSTOMER), "CUSTOMER")


def count_rows(session, model) -> int:
    return session.execute(select(func.count()).select_from(model)).scalar_one()


COUNTED_MODELS = (
    Tenant,
    Project,
    Wallet,
    AuditLog,
    WalletTransaction,
    DomainOutbox,
    IntegrationCredential,
    ProjectWebhookSecret,
    UsageMeterType,
    UsageMeterComponent,
    AiProvider,
    AiModel,
    AiModelAlias,
    ProviderPriceVersion,
    ProviderPriceComponent,
    PricingRule,
    PricingRuleComponent,
    FxRateVersion,
    FxFetchAttempt,
    AiClientKey,
)


def row_counts(application: FastAPI) -> dict[str, int]:
    """账本与出站事件也数进来：调账接口漏了鉴权的话，这两张表会多行（AIH-TASK-011）。

    凭据表（AIH-TASK-012）、出站签名密钥表（AIH-TASK-019）、AI 目录的五张表（AIH-TASK-025）、
    供应商价格的两张表（AIH-TASK-026）、定价规则的两张表（AIH-TASK-027）与汇率的两张表
    （AIH-TASK-041）同理。
    """
    with application.state.session_factory() as session:
        return {model.__tablename__: count_rows(session, model) for model in COUNTED_MODELS}


NO_ROWS = {
    "tenants": 0,
    "projects": 0,
    "wallets": 0,
    "audit_logs": 0,
    "wallet_transactions": 0,
    "domain_outbox": 0,
    "integration_credentials": 0,
    "project_webhook_secrets": 0,
    "usage_meter_types": 0,
    "usage_meter_components": 0,
    "ai_providers": 0,
    "ai_models": 0,
    "ai_model_aliases": 0,
    "provider_price_versions": 0,
    "provider_price_components": 0,
    "pricing_rules": 0,
    "pricing_rule_components": 0,
    "fx_rate_versions": 0,
    "fx_fetch_attempts": 0,
    "ai_client_keys": 0,
}


def audits(application: FastAPI, action: AuditAction) -> list[AuditLog]:
    statement = select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.id)
    with application.state.session_factory() as session:
        return list(session.execute(statement).scalars())


def new_customer(client: TestClient, headers: dict[str, str], **fields: object) -> dict:
    body = {"company_name": "Acme Sdn Bhd", "email": "ops@example.com", **fields}
    response = client.post(CUSTOMERS, json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def test_internal_metering_is_one_way_audited_and_ignores_only_balance(client, app, admin) -> None:
    created = new_customer(client, admin)
    url = f"{CUSTOMERS}/{created['id']}/internal-metering"

    first = client.post(url, json={"reason": "Acuven internal AI validation"}, headers=admin)

    assert first.status_code == 200, first.text
    detail = first.json()["data"]
    assert detail["billing_mode"] == "INTERNAL_METERED_ONLY"
    assert detail["billing_status"] == "SUSPENDED"
    assert detail["ai_service_enabled"] is True
    assert detail["wallet"]["balance"] == "0.00000000"
    assert detail["status_version"] == created["status_version"] + 1
    assert len(audits(app, AuditAction.INTERNAL_BILLING_MODE_SET)) == 1

    repeated = client.post(url, json={"reason": "Repeated request"}, headers=admin)
    assert repeated.status_code == 200
    assert len(audits(app, AuditAction.INTERNAL_BILLING_MODE_SET)) == 1

    disabled = client.post(
        f"{CUSTOMERS}/{created['id']}/account-status",
        json={"account_status": "DISABLED", "reason": "Safety pause"},
        headers=admin,
    )
    assert disabled.status_code == 200
    assert disabled.json()["data"]["ai_service_enabled"] is False


def test_internal_metering_refuses_a_tenant_with_issued_credentials(client, app, admin) -> None:
    created = new_customer(client, admin)
    project = new_project(client, admin, created["id"])
    probe_credential(app, project["id"])

    response = client.post(
        f"{CUSTOMERS}/{created['id']}/internal-metering",
        json={"reason": "Too late"},
        headers=admin,
    )

    assert (response.status_code, error_code(response)) == (409, "INTERNAL_METERING_NOT_ELIGIBLE")
    detail = client.get(f"{CUSTOMERS}/{created['id']}", headers=admin).json()["data"]
    assert detail["billing_mode"] == "PREPAID"
    assert audits(app, AuditAction.INTERNAL_BILLING_MODE_SET) == []


@pytest.mark.parametrize("status", list(SubscriptionStatus))
def test_internal_metering_refuses_a_tenant_that_ever_had_a_subscription(
    client, app, admin, status
) -> None:
    """设计闸门 #952 v9 §7「内部计量前置条件」：有过月费为 0 的订阅（不留账本，钱包仍是版本 0、
    余额 0；任何状态都算）→ 409，什么都不写。"""
    created = new_customer(client, admin)
    project = new_project(client, admin, created["id"])
    zero_fee_subscription(app, project["id"], status)
    before = row_counts(app)
    detail_before = client.get(f"{CUSTOMERS}/{created['id']}", headers=admin).json()["data"]
    assert (detail_before["wallet"]["balance"], detail_before["wallet"]["version"]) == (
        "0.00000000",
        0,
    )

    response = client.post(
        f"{CUSTOMERS}/{created['id']}/internal-metering",
        json={"reason": "Too late"},
        headers=admin,
    )

    assert (response.status_code, error_code(response)) == (409, "INTERNAL_METERING_NOT_ELIGIBLE")
    assert row_counts(app) == before
    detail = client.get(f"{CUSTOMERS}/{created['id']}", headers=admin).json()["data"]
    assert detail == detail_before
    assert audits(app, AuditAction.INTERNAL_BILLING_MODE_SET) == []


def test_a_closed_tenant_with_a_subscription_is_refused_as_closed(client, app, admin) -> None:
    """判定次序：`ACCOUNT_CLOSED` 先于订阅检查（`INTERNAL_METERING_NOT_ELIGIBLE`），什么都不写。"""
    created = new_customer(client, admin)
    project = new_project(client, admin, created["id"])
    zero_fee_subscription(app, project["id"], SubscriptionStatus.ENDED)
    set_tenant(app, created["id"], account_status=AccountStatus.CLOSED)
    before = row_counts(app)
    detail_before = client.get(f"{CUSTOMERS}/{created['id']}", headers=admin).json()["data"]

    response = client.post(
        f"{CUSTOMERS}/{created['id']}/internal-metering",
        json={"reason": "Too late"},
        headers=admin,
    )

    assert (response.status_code, error_code(response)) == (409, "ACCOUNT_CLOSED")
    assert row_counts(app) == before
    detail = client.get(f"{CUSTOMERS}/{created['id']}", headers=admin).json()["data"]
    assert detail == detail_before
    assert audits(app, AuditAction.INTERNAL_BILLING_MODE_SET) == []


def test_an_internal_tenant_with_a_subscription_keeps_the_idempotent_return(
    client, app, admin
) -> None:
    """判定次序：「已是内部计量」的幂等返回先于订阅检查。订阅直接写库造出（§7「非预付不收费」
    同样的造法）；重复请求仍是 200，什么都不写。"""
    created = new_customer(client, admin)
    project = new_project(client, admin, created["id"])
    url = f"{CUSTOMERS}/{created['id']}/internal-metering"
    first = client.post(url, json={"reason": "Acuven internal AI validation"}, headers=admin)
    assert first.status_code == 200, first.text
    zero_fee_subscription(app, project["id"], SubscriptionStatus.ACTIVE)
    before = row_counts(app)

    repeated = client.post(url, json={"reason": "Repeated request"}, headers=admin)

    assert repeated.status_code == 200, repeated.text
    # 订阅是两次请求之间写进去的：只有 `allowance_projects` 不同（AIH-TASK-321，真实值）。
    again = dict(repeated.json()["data"])
    assert again.pop("allowance_projects") == [{"project_id": project["id"], "name": "Chatbot"}]
    assert again == {
        key: value for key, value in first.json()["data"].items() if key != "allowance_projects"
    }
    assert first.json()["data"]["allowance_projects"] == []
    assert row_counts(app) == before
    assert len(audits(app, AuditAction.INTERNAL_BILLING_MODE_SET)) == 1


def test_another_tenants_subscription_does_not_block_internal_metering(client, app, admin) -> None:
    other = new_customer(client, admin, email="other@example.com")
    theirs = new_project(client, admin, other["id"])
    zero_fee_subscription(app, theirs["id"], SubscriptionStatus.ACTIVE)
    created = new_customer(client, admin)

    response = client.post(
        f"{CUSTOMERS}/{created['id']}/internal-metering",
        json={"reason": "Acuven internal AI validation"},
        headers=admin,
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["billing_mode"] == "INTERNAL_METERED_ONLY"


def set_tenant(application: FastAPI, customer_id: str, **values: object) -> None:
    """Write tenant columns directly (fixture data, not a business transition)."""
    with application.state.session_factory() as session:
        session.execute(update(Tenant).where(Tenant.public_id == customer_id).values(**values))
        session.commit()


def zero_fee_subscription(
    application: FastAPI, project_id: str, status: SubscriptionStatus
) -> None:
    """A subscription with `monthly_fee = 0` on the project, written directly (no ledger row)."""
    moment = utc_now().replace(microsecond=0)
    ends_at = moment + dt.timedelta(days=30)
    ended = status is SubscriptionStatus.ENDED
    with application.state.session_factory() as session:
        project = session.execute(
            select(Project).where(Project.public_id == project_id)
        ).scalar_one()
        session.add(
            ProjectSubscription(
                public_id=str(uuid.uuid4()),
                tenant_id=project.tenant_id,
                project_id=project.id,
                status=status,
                monthly_fee=Decimal(0),
                allowance_amount=Decimal(10),
                anchor_at=moment,
                anchor_index=0,
                last_sequence=1,
                current_ends_at=ends_at,
                next_charge_at=None if ended else ends_at - dt.timedelta(days=1),
                cancel_at_period_end=False,
                idempotency_key=f"internal-metering-test-{uuid.uuid4().hex}",
                request_fingerprint="0" * 64,
                allowance_available=status is SubscriptionStatus.ACTIVE,
                past_due_at=moment if status is SubscriptionStatus.PAST_DUE else None,
                ended_at=moment if ended else None,
                created_by=None,
                created_at=moment,
                updated_at=moment,
            )
        )
        session.commit()


def new_project(
    client: TestClient, headers: dict[str, str], customer_id: str, **fields: object
) -> dict:
    body = {"name": "Chatbot", **fields}
    response = client.post(f"{CUSTOMERS}/{customer_id}/projects", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


def probe_credential(application: FastAPI, project_id: str) -> None:
    """An ACTIVE version 1 of `PROBE_API_KEY` under the project, written directly.

    不经接口建：那样 `secret` 是随机的，而这里只需要一行能被路径找到的凭据。
    """
    with application.state.session_factory() as session:
        project = session.execute(
            select(Project).where(Project.public_id == project_id)
        ).scalar_one()
        insert_credential(
            session,
            tenant_id=project.tenant_id,
            project_id=project.id,
            api_key=PROBE_API_KEY,
            key_version=1,
            encrypted_secret="not-a-real-ciphertext",
            encryption_key_version=1,
            now=utc_now().replace(microsecond=0),
        )
        session.commit()


def probe_webhook_secret(application: FastAPI, project_id: str) -> None:
    """A PENDING version 1 under the project, written directly (AIH-TASK-019).

    PENDING：漏了鉴权的启用与退役处理函数会真的改它，而不是碰巧 404。
    """
    with application.state.session_factory() as session:
        project = session.execute(
            select(Project).where(Project.public_id == project_id)
        ).scalar_one()
        insert_pending(
            session,
            tenant_id=project.tenant_id,
            project_id=project.id,
            key_version=1,
            encrypted_secret="not-a-real-ciphertext",
            encryption_key_version=1,
            now=utc_now().replace(microsecond=0),
        )
        session.commit()


def probe_ai_client_key(application: FastAPI, project_id: str) -> None:
    """An ACTIVE key makes an unauthenticated revoke observably destructive if auth is omitted."""
    with application.state.session_factory() as session:
        project = session.execute(
            select(Project).where(Project.public_id == project_id)
        ).scalar_one()
        session.add(
            AiClientKey(
                tenant_id=project.tenant_id,
                project_id=project.id,
                client_id=PROBE_AI_CLIENT_ID,
                token_sha256="0" * 64,
                status=AiClientKeyStatus.ACTIVE,
                created_at=utc_now().replace(microsecond=0),
                revoked_at=None,
            )
        )
        session.commit()


def probe_catalog(application: FastAPI) -> None:
    """ACTIVE meter type, provider and model, plus an untruncated alias segment (AIH-TASK-025).

    都用 `PROBE_CATALOG_ID` 作 public_id，直接写库：漏了鉴权的处理函数会真的找到它们。
    另有一份完整的价格草稿（AIH-TASK-026），建草稿人是已有的第一个 ADMIN。
    """
    now = utc_now().replace(microsecond=0)
    with application.state.session_factory() as session:
        meter_type = UsageMeterType(
            public_id=PROBE_CATALOG_ID,
            code="PROBE",
            display_name="Probe",
            payload_shape=PayloadShape.QUANTITY,
            unit="UNIT",
            quantity_kind=QuantityKind.DECIMAL,
            created_at=now,
            updated_at=now,
        )
        provider = AiProvider(
            public_id=PROBE_CATALOG_ID,
            code="probe",
            display_name="Probe",
            created_at=now,
            updated_at=now,
        )
        session.add_all([meter_type, provider])
        session.flush()
        model = AiModel(
            public_id=PROBE_CATALOG_ID,
            provider_id=provider.id,
            code="probe-model",
            display_name="Probe",
            created_at=now,
            updated_at=now,
        )
        component = UsageMeterComponent(
            meter_type_id=meter_type.id,
            payload_shape=PayloadShape.QUANTITY,
            component_code="PROBE",
            quantity_field="quantity",
            created_at=now,
        )
        session.add_all([model, component])
        session.flush()
        session.add(
            AiModelAlias(
                public_id=PROBE_CATALOG_ID,
                provider_id=provider.id,
                model_id=model.id,
                alias="probe-alias",
                created_at=now,
            )
        )
        # 一份完整的价格草稿（AIH-TASK-026）：漏了鉴权的改、发布、丢弃会真的改它。
        creator = select(User.id).where(User.role == UserRole.ADMIN).order_by(User.id).limit(1)
        version = ProviderPriceVersion(
            public_id=PROBE_CATALOG_ID,
            provider_id=provider.id,
            model_id=model.id,
            source_currency="USD",
            source_type=PriceSourceType.MANUAL,
            source_reference="Probe",
            status=PriceVersionStatus.DRAFT,
            created_by=session.execute(creator).scalar_one(),
            created_at=now,
            updated_at=now,
        )
        session.add(version)
        session.flush()
        session.add(
            ProviderPriceComponent(
                provider_price_version_id=version.id,
                usage_meter_component_id=component.id,
                unit_quantity=1,
                rate_amount=1,
                created_at=now,
            )
        )
        # 一份完整的 FIXED_RATE 规则草稿（AIH-TASK-027）：漏了鉴权的改、发布、丢弃会真的改它。
        rule = PricingRule(
            public_id=PROBE_CATALOG_ID,
            priority_scope=PricingScope.GLOBAL_PROVIDER_MODEL,
            provider_id=provider.id,
            model_id=model.id,
            strategy=PricingStrategy.FIXED_RATE,
            status=PricingRuleStatus.DRAFT,
            created_by=version.created_by,
            created_at=now,
            updated_at=now,
        )
        session.add(rule)
        session.flush()
        session.add(
            PricingRuleComponent(
                pricing_rule_id=rule.id,
                strategy=PricingStrategy.FIXED_RATE,
                usage_meter_component_id=component.id,
                unit_quantity=1,
                rate_amount=1,
                currency="MYR",
                created_at=now,
            )
        )
        # 一份手工汇率草稿（AIH-TASK-041）：漏了鉴权的改、发布、丢弃会真的改它。虚构的汇率。
        session.add(
            FxRateVersion(
                public_id=PROBE_CATALOG_ID,
                base_currency="EUR",
                quote_currency="MYR",
                rate=Decimal("1.2345678901"),
                source=FxRateSourceType.MANUAL,
                source_reference="Probe",
                observed_at=now,
                status=FxRateStatus.DRAFT,
                created_by=version.created_by,
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()


def stored_catalog(application: FastAPI) -> list[tuple]:
    """What PATCH and retire change: statuses, names, `updated_at`, and segment ends.

    价格版本（AIH-TASK-026）同理：状态、来源、区间与 `updated_at`，以及分量的单价。
    """
    editable = [
        select(model.code, model.display_name, model.status, model.updated_at).order_by(model.id)
        for model in (UsageMeterType, AiProvider, AiModel)
    ]
    ends = (AiModelAlias.alias, AiModelAlias.effective_to, AiModelAlias.closed_at)
    segments = select(*ends).order_by(AiModelAlias.id)
    versions = select(
        ProviderPriceVersion.status,
        ProviderPriceVersion.source_reference,
        ProviderPriceVersion.effective_from,
        ProviderPriceVersion.effective_to,
        ProviderPriceVersion.updated_at,
    ).order_by(ProviderPriceVersion.id)
    rates = select(ProviderPriceComponent.rate_amount).order_by(ProviderPriceComponent.id)
    # 定价规则（AIH-TASK-027）：状态、策略、倍数、区间与 `updated_at`，以及分量的单价。
    rules = select(
        PricingRule.status,
        PricingRule.strategy,
        PricingRule.markup_multiplier,
        PricingRule.effective_from,
        PricingRule.effective_to,
        PricingRule.updated_at,
    ).order_by(PricingRule.id)
    rule_rates = select(PricingRuleComponent.rate_amount).order_by(PricingRuleComponent.id)
    # 汇率（AIH-TASK-041）：汇率、出处、状态、区间与 `updated_at`。
    fx = select(
        FxRateVersion.rate,
        FxRateVersion.source_reference,
        FxRateVersion.status,
        FxRateVersion.effective_from,
        FxRateVersion.effective_to,
        FxRateVersion.updated_at,
    ).order_by(FxRateVersion.id)
    stored: list[tuple] = []
    with application.state.session_factory() as session:
        for statement in [*editable, segments, versions, rates, rules, rule_rates, fx]:
            stored += [tuple(row) for row in session.execute(statement)]
    return stored


def stored_webhook_secrets(application: FastAPI) -> list[tuple]:
    statement = select(
        ProjectWebhookSecret.key_version,
        ProjectWebhookSecret.status,
        ProjectWebhookSecret.activated_at,
        ProjectWebhookSecret.retired_at,
    ).order_by(ProjectWebhookSecret.id)
    with application.state.session_factory() as session:
        return [tuple(row) for row in session.execute(statement)]


def stored_ai_client_keys(application: FastAPI) -> list[tuple]:
    statement = select(AiClientKey.client_id, AiClientKey.status, AiClientKey.revoked_at).order_by(
        AiClientKey.id
    )
    with application.state.session_factory() as session:
        return [tuple(row) for row in session.execute(statement)]


def stored_credentials(application: FastAPI) -> list[tuple]:
    statement = select(
        IntegrationCredential.public_api_key,
        IntegrationCredential.key_version,
        IntegrationCredential.status,
        IntegrationCredential.valid_until,
        IntegrationCredential.revoked_at,
    ).order_by(IntegrationCredential.id)
    with application.state.session_factory() as session:
        return [tuple(row) for row in session.execute(statement)]


def error_code(response) -> str:
    body = response.json()
    assert set(body) == ENVELOPE_FIELDS
    assert body["success"] is False
    assert body["data"] is None
    return body["error"]["code"]


# --- 建客户 ---------------------------------------------------------------------


def test_an_admin_creates_a_customer_with_an_empty_wallet(client, app, admin, admin_id) -> None:
    response = client.post(
        CUSTOMERS,
        json={
            "company_name": "  Acme Sdn Bhd  ",
            "email": "ops@example.com",
            "contact_name": "Contact Person",
            "phone": "+60 3-0000 0000",
        },
        headers={**admin, "User-Agent": "admin-console-test"},
    )

    assert response.status_code == 201
    body = response.json()
    assert set(body) == ENVELOPE_FIELDS
    assert body["success"] is True
    assert body["error"] is None
    data = body["data"]
    # 字段白名单：没有内部自增 id、没有 low_balance_threshold、没有成本或毛利。
    assert set(data) == DETAIL_FIELDS
    assert set(data["wallet"]) == WALLET_FIELDS
    assert str(uuid.UUID(data["id"])) == data["id"]
    assert data["company_name"] == "Acme Sdn Bhd"
    assert (data["email"], data["contact_name"], data["phone"]) == (
        "ops@example.com",
        "Contact Person",
        "+60 3-0000 0000",
    )
    assert (data["billing_status"], data["status_version"]) == ("SUSPENDED", 0)
    # 新租户默认 ENABLED，不是跃迁：版本仍是 0（AIH-TASK-020 设计 §9）。
    assert data["account_status"] == "ENABLED"
    assert data["wallet"] == {"currency": "MYR", "balance": "0.00000000", "version": 0}
    # 没有订阅：空列表，AI 状态照旧按余额（AIH-TASK-321）。
    assert (data["allowance_projects"], data["ai_service_enabled"]) == ([], False)

    assert row_counts(app) == {**NO_ROWS, "tenants": 1, "wallets": 1, "audit_logs": 1}
    [audit] = audits(app, AuditAction.CUSTOMER_CREATE)
    assert (audit.actor_user_id, audit.actor_role) == (admin_id, "ADMIN")
    assert (audit.entity_type, audit.entity_id) == ("tenant", data["id"])
    assert audit.user_agent == "admin-console-test"
    assert json.loads(audit.after_state or "{}") == {
        "public_id": data["id"],
        "company_name": "Acme Sdn Bhd",
        "billing_status": "SUSPENDED",
        "wallet_currency": "MYR",
    }
    for personal in ("ops@example.com", "Contact Person", "+60 3-0000 0000"):
        assert personal not in (audit.after_state or "")


def test_blank_optional_fields_are_stored_as_null(client, admin) -> None:
    created = new_customer(client, admin, contact_name="", phone="   ")

    assert (created["contact_name"], created["phone"]) == (None, None)
    fetched = client.get(f"{CUSTOMERS}/{created['id']}", headers=admin).json()["data"]
    assert (fetched["contact_name"], fetched["phone"]) == (None, None)


# --- 鉴权 -----------------------------------------------------------------------


def probe_route(
    client: TestClient, application: FastAPI, headers: dict[str, str], path: str
) -> tuple[str, str, str]:
    """Seed a customer, project, credentials and catalog; return their ids and the filled URL.

    路径参数填真实的客户、项目与凭据：漏了鉴权的处理函数会真的成功，而不是碰巧 404。
    """
    customer_id = new_customer(client, headers)["id"]
    project_id = new_project(client, headers, customer_id)["id"]
    probe_credential(application, project_id)
    probe_webhook_secret(application, project_id)
    probe_ai_client_key(application, project_id)
    probe_catalog(application)
    url = (
        path.replace("{customer_id}", customer_id)
        .replace("{project_id}", project_id)
        .replace("{api_key}", PROBE_API_KEY)
        .replace("{client_id}", PROBE_AI_CLIENT_ID)
        .replace("{key_version}", "1")
    )
    for name in (
        "meter_type_id",
        "provider_id",
        "model_id",
        "alias_id",
        "price_version_id",
        "rule_id",
        "fx_rate_id",
        "usage_event_id",
        "payment_id",
        "receipt_id",
        "reconciliation_id",
        "rebill_id",
    ):
        url = url.replace("{" + name + "}", PROBE_CATALOG_ID)
    if path in (USAGE_ANALYTICS_ROUTE, USAGE_ANALYTICS_EXPORT_ROUTE):
        url += (
            "?group_by=provider&occurred_from=2026-01-01T00:00:00Z&occurred_to=2026-01-02T00:00:00Z"
        )
    if path == PROVIDER_COST_MONTHS_ROUTE:
        url += "?provider_code=probe"
    return customer_id, project_id, url


def all_table_counts(application: FastAPI) -> dict[str, int]:
    """Row counts of every table the models define, not just `COUNTED_MODELS` (design #886 §7)."""
    with application.state.session_factory() as session:
        return {
            table.name: session.execute(select(func.count()).select_from(table)).scalar_one()
            for table in Base.metadata.sorted_tables
        }


def readonly_headers(application: FastAPI) -> dict[str, str]:
    user_id = make_user(application, role=UserRole.ADMIN_READONLY)
    return token_for(application, user_id, "ADMIN_READONLY")


WRITE_ROUTES = [(method, path) for method, path in ADMIN_ROUTES if method != "GET"]
READ_ROUTES = [(method, path) for method, path in ADMIN_ROUTES if method == "GET"]


def test_the_admin_routes_are_exactly_the_expected_ones() -> None:
    """既防枚举落空（下面的参数化用例一条都不跑也是绿的），也逼新增接口补进来。"""
    assert set(ADMIN_ROUTES) == EXPECTED_ADMIN_ROUTES


@pytest.mark.parametrize("caller", ["anonymous", "customer"])
@pytest.mark.parametrize(("method", "path"), ADMIN_ROUTES, ids=ROUTE_IDS)
def test_every_admin_route_refuses_non_admins(
    client, app, admin, method: str, path: str, caller: str
) -> None:
    """INV-8：匿名 401、CUSTOMER 403，且不写库 —— 漏调 `require_admin` 的接口在这里红。"""
    customer_id, project_id, url = probe_route(client, app, admin, path)
    headers = {} if caller == "anonymous" else customer_headers(app)
    before, stored = row_counts(app), stored_tenant(app, customer_id)
    project = stored_project(app, project_id)
    credentials = stored_credentials(app)
    webhook_secrets = stored_webhook_secrets(app)
    ai_client_keys = stored_ai_client_keys(app)
    catalog = stored_catalog(app)

    response = client.request(method, url, json=VALID_BODIES.get((method, path)), headers=headers)

    expected = (401, "TOKEN_INVALID") if caller == "anonymous" else (403, "ADMIN_REQUIRED")
    assert (response.status_code, error_code(response)) == expected
    # 行数看不出 UPDATE，所以客户行逐列再比一次（编辑接口漏了鉴权会在这里红）。
    assert row_counts(app) == before
    assert stored_tenant(app, customer_id) == stored
    # 项目行同理：集成状态与地址两个接口改的是已有行（AIH-TASK-050）。
    assert stored_project(app, project_id) == project
    # 凭据行同理：吊销与轮换改的是已有行的状态与截止时间。
    assert stored_credentials(app) == credentials
    # 签名密钥行同理：启用与退役改的是已有行的状态与时间（AIH-TASK-019）。
    assert stored_webhook_secrets(app) == webhook_secrets
    assert stored_ai_client_keys(app) == ai_client_keys
    # AI 目录同理：PATCH 改状态与名字，撤销改段的终点（AIH-TASK-025）；价格草稿的改、发布、
    # 丢弃改版本行（AIH-TASK-026）。
    assert stored_catalog(app) == catalog


@pytest.mark.parametrize(
    ("method", "path"), WRITE_ROUTES, ids=[f"{m} {p}" for m, p in WRITE_ROUTES]
)
def test_every_admin_write_route_refuses_the_readonly_role(
    client, app, admin, method: str, path: str
) -> None:
    """Design #886 §7: ADMIN_READONLY gets 403 `ADMIN_REQUIRED` on every non-GET admin route.

    带合法请求体，保证 422 不会先于 403 出现；所有表的行数与已有行的内容都不变。
    """
    assert WRITE_ROUTES
    customer_id, project_id, url = probe_route(client, app, admin, path)
    headers = readonly_headers(app)
    before, stored = all_table_counts(app), stored_tenant(app, customer_id)
    project = stored_project(app, project_id)
    credentials = stored_credentials(app)
    webhook_secrets = stored_webhook_secrets(app)
    ai_client_keys = stored_ai_client_keys(app)
    catalog = stored_catalog(app)

    response = client.request(method, url, json=VALID_BODIES.get((method, path)), headers=headers)

    assert (response.status_code, error_code(response)) == (403, "ADMIN_REQUIRED")
    assert all_table_counts(app) == before
    assert stored_tenant(app, customer_id) == stored
    assert stored_project(app, project_id) == project
    assert stored_credentials(app) == credentials
    assert stored_webhook_secrets(app) == webhook_secrets
    assert stored_ai_client_keys(app) == ai_client_keys
    assert stored_catalog(app) == catalog


@pytest.mark.parametrize(("method", "path"), READ_ROUTES, ids=[f"{m} {p}" for m, p in READ_ROUTES])
def test_every_admin_read_route_admits_the_readonly_role_and_writes_no_business_data(
    app, admin, method: str, path: str
) -> None:
    """Design #886 §7 and §10 assumption 1: no GET is 403 `ADMIN_REQUIRED` for ADMIN_READONLY,
    and no GET changes any table but `audit_logs` (who looked at what is allowed).

    只断言「不是 `ADMIN_REQUIRED`」：占位 id 让多数接口回 404 或 422，那是处理函数自己的结果，
    说明已经过了鉴权。服务端异常不抛进用例，由行数断言兜底。
    """
    assert READ_ROUTES
    client = TestClient(app, raise_server_exceptions=False)
    _, _, url = probe_route(client, app, admin, path)
    headers = readonly_headers(app)
    before = all_table_counts(app)

    response = client.request(method, url, headers=headers)

    if response.status_code == 403:
        assert error_code(response) != "ADMIN_REQUIRED", response.text
    after = all_table_counts(app)
    before.pop("audit_logs")
    after.pop("audit_logs")
    assert after == before


def test_the_readonly_role_reads_the_same_as_an_admin(client, app, admin) -> None:
    """Design #886 §1 completion 1: a GET returns what ADMIN gets."""
    new_customer(client, admin)

    as_admin = client.get(CUSTOMERS, headers=admin)
    as_readonly = client.get(CUSTOMERS, headers=readonly_headers(app))

    assert (as_admin.status_code, as_readonly.status_code) == (200, 200)
    assert as_readonly.json()["data"] == as_admin.json()["data"]


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("bad", 401), ("pending", 401), ("disabled", 401), ("wrong_scheme", 401), ("admin", 200)],
)
def test_token_kinds(client, app, admin_id, kind: str, expected: int) -> None:
    settings = app.state.settings
    headers = {
        "bad": lambda: bearer("not-a-token"),
        # ⚠️ 2FA 的 pending 令牌不是访问令牌，拿它调业务接口必须被拒。
        "pending": lambda: bearer(
            issue_pending_2fa_token(settings, user_id=admin_id, now=utc_now(), ttl_seconds=600)
        ),
        # 停用的账号立刻失效，不等访问令牌过期。
        "disabled": lambda: token_for(app, make_user(app, status=UserStatus.DISABLED)),
        "wrong_scheme": lambda: {"Authorization": token_for(app, admin_id)["Authorization"][7:]},
        "admin": lambda: token_for(app, admin_id),
    }[kind]()

    response = client.get(CUSTOMERS, headers=headers)

    assert response.status_code == expected
    if expected == 401:
        assert error_code(response) == "TOKEN_INVALID"


def test_a_demoted_admin_is_refused_at_once(client, app, admin, admin_id) -> None:
    """角色以数据库为准：降权即时生效，手上的访问令牌不再管用。"""
    assert client.get(CUSTOMERS, headers=admin).status_code == 200
    with app.state.session_factory() as session:
        session.execute(update(User).where(User.id == admin_id).values(role=UserRole.CUSTOMER))
        session.commit()

    response = client.get(CUSTOMERS, headers=admin)

    assert (response.status_code, error_code(response)) == (403, "ADMIN_REQUIRED")


def test_the_role_claim_in_the_token_is_not_trusted(client, app) -> None:
    customer_id = make_user(app, role=UserRole.CUSTOMER)

    response = client.get(CUSTOMERS, headers=token_for(app, customer_id, role="ADMIN"))

    assert (response.status_code, error_code(response)) == (403, "ADMIN_REQUIRED")


def test_without_a_database_the_admin_routes_say_so(tmp_path) -> None:
    application = create_app(settings_for(tmp_path))
    token = issue_access_token(
        application.state.settings, user_id=1, role="ADMIN", session_id="s", now=utc_now()
    )

    response = TestClient(application).get(CUSTOMERS, headers=bearer(token))

    assert (response.status_code, error_code(response)) == (503, "DATABASE_NOT_CONFIGURED")


# --- 校验边界 -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("company_name", "expected"),
    [
        ("", 422),
        ("   ", 422),
        ("x" * 256, 422),
        ("x" * 255, 201),
        # 先去首尾空白再量长度。
        ("  " + "x" * 255 + "  ", 201),
    ],
    ids=["empty", "blank", "256", "255", "255-padded"],
)
def test_company_name_bounds(client, app, admin, company_name: str, expected: int) -> None:
    response = client.post(
        CUSTOMERS, json={"company_name": company_name, "email": "ops@example.com"}, headers=admin
    )

    assert response.status_code == expected
    if expected == 422:
        assert error_code(response) == "VALIDATION_ERROR"
        assert row_counts(app) == NO_ROWS
    else:
        assert response.json()["data"]["company_name"] == "x" * 255


@pytest.mark.parametrize(
    "fields",
    [
        {"email": "not-an-email"},
        {"email": "a" * 310 + "@example.com"},
        {"contact_name": "x" * 256},
        {"phone": "1" * 33},
        {"company_name": None},
    ],
    ids=["email-format", "email-length", "contact-256", "phone-33", "company-null"],
)
def test_invalid_customer_fields_are_rejected(client, app, admin, fields: dict) -> None:
    body = {"company_name": "Acme Sdn Bhd", "email": "ops@example.com", **fields}

    response = client.post(CUSTOMERS, json=body, headers=admin)

    assert (response.status_code, error_code(response)) == (422, "VALIDATION_ERROR")
    assert row_counts(app) == NO_ROWS


@pytest.mark.parametrize(
    "extra",
    [
        {"tenant_id": 1},
        {"billing_status": "ACTIVE"},
        {"public_id": "00000000-0000-4000-8000-000000000000"},
        {"id": "00000000-0000-4000-8000-000000000000"},
        {"balance": "100.00000000"},
    ],
    ids=["tenant_id", "billing_status", "public_id", "id", "balance"],
)
def test_the_customer_body_refuses_extra_fields(client, app, admin, extra: dict) -> None:
    """客户不能经请求体指定 id、计费状态或余额（extra="forbid"）。"""
    body = {"company_name": "Acme Sdn Bhd", "email": "ops@example.com", **extra}

    response = client.post(CUSTOMERS, json=body, headers=admin)

    assert (response.status_code, error_code(response)) == (422, "VALIDATION_ERROR")
    assert row_counts(app) == NO_ROWS


@pytest.mark.parametrize(
    "body",
    [
        {"name": "   "},
        {"name": "x" * 256},
        {"name": "Chatbot", "description": "x" * 1001},
        {"name": "Chatbot", "tenant_id": 1},
        {"name": "Chatbot", "customer_id": "00000000-0000-4000-8000-000000000000"},
    ],
    ids=["blank", "name-256", "description-1001", "tenant_id", "customer_id"],
)
def test_invalid_project_bodies_are_rejected(client, app, admin, body: dict) -> None:
    customer_id = new_customer(client, admin)["id"]
    before = row_counts(app)

    response = client.post(f"{CUSTOMERS}/{customer_id}/projects", json=body, headers=admin)

    assert (response.status_code, error_code(response)) == (422, "VALIDATION_ERROR")
    assert row_counts(app) == before


@pytest.mark.parametrize("listing", ["customers", "projects"])
@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("page_size=0", 422),
        ("page_size=101", 422),
        ("page_size=100", 200),
        ("page=0", 422),
        ("page=10001", 422),
        ("page=10000", 200),
        ("page=abc", 422),
    ],
)
def test_paging_bounds(client, admin, listing: str, query: str, expected: int) -> None:
    """超出范围是 422，不静默截断（spec §108）。"""
    customer_id = new_customer(client, admin)["id"]
    base = CUSTOMERS if listing == "customers" else f"{CUSTOMERS}/{customer_id}/projects"

    response = client.get(f"{base}?{query}", headers=admin)

    assert response.status_code == expected
    if expected == 422:
        assert error_code(response) == "VALIDATION_ERROR"
    else:
        # 合法边界照常回一页；远在末页之后的那一页是空列表。
        page = response.json()["data"]
        assert set(page) == PAGE_FIELDS
        if "page=10000" in query:
            assert page["items"] == []


# --- 分页 -----------------------------------------------------------------------


def test_customers_are_paged_newest_first(client, admin) -> None:
    created = [new_customer(client, admin, company_name=f"Company {n}")["id"] for n in range(25)]
    newest_first = created[::-1]

    def page(number: int) -> dict:
        response = client.get(CUSTOMERS, params={"page": number, "page_size": 20}, headers=admin)
        assert response.status_code == 200
        return response.json()["data"]

    first, second, beyond = page(1), page(2), page(3)

    assert [item["id"] for item in first["items"]] == newest_first[:20]
    assert [item["id"] for item in second["items"]] == newest_first[20:]
    assert beyond["items"] == []
    assert [p["total"] for p in (first, second, beyond)] == [25, 25, 25]
    assert [(p["page"], p["page_size"]) for p in (first, second, beyond)] == [
        (1, 20),
        (2, 20),
        (3, 20),
    ]
    # 列表项是客户详情去掉 wallet。
    assert all(set(item) == CUSTOMER_FIELDS for item in first["items"] + second["items"])


def test_listing_defaults_to_the_first_page_of_twenty(client, admin) -> None:
    new_customer(client, admin)

    page = client.get(CUSTOMERS, headers=admin).json()["data"]

    assert (page["page"], page["page_size"], page["total"]) == (1, 20, 1)


# --- 订阅额度的租户级显示（AIH-TASK-321，设计闸门 #952 v9 §2.4） ------------------------
# 余额都是 0（`SUSPENDED`）：AI 状态只取决于额度与账户状态。
# 订阅直接写库（`zero_fee_subscription`）：`ACTIVE` 的已公布有额度，
# `PAST_DUE` / `ENDED` 的没有（CHECK 的要求）。


def shown_detail(client: TestClient, headers: dict[str, str], customer_id: str) -> dict:
    response = client.get(f"{CUSTOMERS}/{customer_id}", headers=headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert set(data) == DETAIL_FIELDS
    assert all(set(item) == ALLOWANCE_PROJECT_FIELDS for item in data["allowance_projects"])
    assert (data["wallet"]["balance"], data["billing_status"]) == ("0.00000000", "SUSPENDED")
    return data


def listed_items(client: TestClient, headers: dict[str, str]) -> dict[str, dict]:
    response = client.get(CUSTOMERS, headers=headers)
    assert response.status_code == 200, response.text
    items = response.json()["data"]["items"]
    assert all(set(item) == CUSTOMER_FIELDS for item in items)
    return {item["id"]: item for item in items}


def set_project_status(application: FastAPI, project_id: str, status: IntegrationStatus) -> None:
    """Write the project's integration status directly (fixture data, not a transition)."""
    with application.state.session_factory() as session:
        session.execute(
            update(Project).where(Project.public_id == project_id).values(integration_status=status)
        )
        session.commit()


def test_one_project_with_an_allowance_turns_ai_on_at_a_zero_balance(client, app, admin) -> None:
    created = new_customer(client, admin)
    chatbot = new_project(client, admin, created["id"])
    new_project(client, admin, created["id"], name="CRM")
    zero_fee_subscription(app, chatbot["id"], SubscriptionStatus.ACTIVE)

    detail = shown_detail(client, admin, created["id"])
    listing = listed_items(client, admin)

    # 只列有额度的那个项目；CRM 没有订阅，不在里面。
    assert detail["allowance_projects"] == [{"project_id": chatbot["id"], "name": "Chatbot"}]
    assert detail["ai_service_enabled"] is True
    assert listing[created["id"]]["ai_service_enabled"] is True


@pytest.mark.parametrize(
    "status", [None, SubscriptionStatus.PAST_DUE, SubscriptionStatus.ENDED], ids=str
)
def test_no_project_with_an_allowance_keeps_ai_off(client, app, admin, status) -> None:
    """没有订阅、欠费、已结束：都不算有额度。没有订阅时除了空列表，响应与以前相同。"""
    created = new_customer(client, admin)
    chatbot = new_project(client, admin, created["id"])
    new_project(client, admin, created["id"], name="CRM")
    if status is not None:
        zero_fee_subscription(app, chatbot["id"], status)

    detail = shown_detail(client, admin, created["id"])
    listing = listed_items(client, admin)

    assert (detail["allowance_projects"], detail["ai_service_enabled"]) == ([], False)
    assert listing[created["id"]]["ai_service_enabled"] is False
    if status is None:
        unchanged = {key: value for key, value in detail.items() if key != "allowance_projects"}
        assert unchanged == {key: created[key] for key in unchanged}


def test_an_allowance_on_a_disabled_project_does_not_count(client, app, admin) -> None:
    """停用的项目有额度也不算；别的客户的额度也不算到这个客户头上（INV-8）。"""
    created = new_customer(client, admin)
    chatbot = new_project(client, admin, created["id"])
    zero_fee_subscription(app, chatbot["id"], SubscriptionStatus.ACTIVE)
    set_project_status(app, chatbot["id"], IntegrationStatus.DISABLED)
    other = new_customer(client, admin, email="other@example.com")
    theirs = new_project(client, admin, other["id"])
    zero_fee_subscription(app, theirs["id"], SubscriptionStatus.ACTIVE)

    detail = shown_detail(client, admin, created["id"])
    their_detail = shown_detail(client, admin, other["id"])
    listing = listed_items(client, admin)

    assert (detail["allowance_projects"], detail["ai_service_enabled"]) == ([], False)
    assert listing[created["id"]]["ai_service_enabled"] is False
    assert their_detail["allowance_projects"] == [{"project_id": theirs["id"], "name": "Chatbot"}]
    assert listing[other["id"]]["ai_service_enabled"] is True


@pytest.mark.parametrize("status", [AccountStatus.DISABLED, AccountStatus.CLOSED], ids=str)
def test_an_allowance_never_lifts_an_account_block(client, app, admin, status) -> None:
    """有额度也不能绕过管理员的停用：项目照常列出，AI 状态仍为假。"""
    created = new_customer(client, admin)
    chatbot = new_project(client, admin, created["id"])
    zero_fee_subscription(app, chatbot["id"], SubscriptionStatus.ACTIVE)
    set_tenant(app, created["id"], account_status=status)

    detail = shown_detail(client, admin, created["id"])
    listing = listed_items(client, admin)

    assert detail["allowance_projects"] == [{"project_id": chatbot["id"], "name": "Chatbot"}]
    assert detail["ai_service_enabled"] is False
    assert listing[created["id"]]["ai_service_enabled"] is False


def test_the_listing_reads_the_allowance_in_a_fixed_number_of_statements(
    client, app, admin
) -> None:
    """列表一次查完整页的额度：一个客户与五个客户的语句数相同，结果逐个正确。"""
    statements: list[str] = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    def count_listing() -> tuple[int, dict[str, dict]]:
        statements.clear()
        event.listen(app.state.engine, "before_cursor_execute", record)
        try:
            listing = listed_items(client, admin)
        finally:
            event.remove(app.state.engine, "before_cursor_execute", record)
        return len(statements), listing

    with_allowance: dict[str, bool] = {}

    def add_customer(number: int, status: SubscriptionStatus | None) -> None:
        created = new_customer(client, admin, email=f"ops{number}@example.com")
        project = new_project(client, admin, created["id"])
        if status is not None:
            zero_fee_subscription(app, project["id"], status)
        with_allowance[created["id"]] = status is SubscriptionStatus.ACTIVE

    add_customer(0, SubscriptionStatus.ACTIVE)
    one, first_listing = count_listing()
    for number, status in enumerate(
        [None, SubscriptionStatus.ACTIVE, SubscriptionStatus.PAST_DUE, SubscriptionStatus.ENDED],
        start=1,
    ):
        add_customer(number, status)
    five, listing = count_listing()

    assert len(first_listing) == 1 and len(listing) == 5
    assert five == one
    assert {key: item["ai_service_enabled"] for key, item in listing.items()} == with_allowance


# --- 编辑客户（AIH-TASK-009） ---------------------------------------------------


def stored_tenant(application: FastAPI, customer_id: str) -> dict:
    with application.state.session_factory() as session:
        tenant = session.execute(select(Tenant).where(Tenant.public_id == customer_id)).scalar_one()
        return {
            column: getattr(tenant, column)
            for column in (
                "company_name",
                "contact_name",
                "email",
                "phone",
                "billing_status",
                "account_status",
                "status_version",
                "low_balance_threshold",
                "updated_at",
            )
        }


def stored_project(application: FastAPI, project_id: str) -> tuple:
    """What the integration-status and status-webhook endpoints change (AIH-TASK-050)."""
    statement = select(
        Project.integration_status,
        Project.status_webhook_url,
        Project.updated_at,
    ).where(Project.public_id == project_id)
    with application.state.session_factory() as session:
        return tuple(session.execute(statement).one())


def test_an_admin_edits_a_customer_and_it_is_audited(client, app, admin, admin_id) -> None:
    created = new_customer(
        client, admin, company_name="Old Name", contact_name=PII_CONTACT, phone=PII_PHONE
    )
    before = row_counts(app)

    response = client.patch(
        f"{CUSTOMERS}/{created['id']}",
        json={"company_name": "  New Name  ", "email": PII_EMAIL, "phone": None},
        headers={**admin, "User-Agent": "admin-console-test"},
    )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert set(data) == DETAIL_FIELDS
    assert (data["company_name"], data["email"], data["contact_name"], data["phone"]) == (
        "New Name",
        PII_EMAIL,
        PII_CONTACT,
        None,
    )
    # 计费状态与钱包不受影响。
    assert (data["billing_status"], data["status_version"]) == ("SUSPENDED", 0)
    assert data["wallet"] == created["wallet"]
    assert client.get(f"{CUSTOMERS}/{created['id']}", headers=admin).json()["data"] == data

    assert row_counts(app) == {**before, "audit_logs": before["audit_logs"] + 1}
    [audit] = audits(app, AuditAction.CUSTOMER_UPDATE)
    assert (audit.actor_user_id, audit.actor_role) == (admin_id, "ADMIN")
    assert (audit.entity_type, audit.entity_id) == ("tenant", created["id"])
    assert audit.user_agent == "admin-console-test"
    assert json.loads(audit.before_state or "{}") == {
        "public_id": created["id"],
        "company_name": "Old Name",
    }
    assert json.loads(audit.after_state or "{}") == {
        "public_id": created["id"],
        "company_name": "New Name",
        "changed_fields": ["company_name", "email", "phone"],
    }
    # 前后状态都不含个人数据的值，旧值新值都不含。
    for personal in (PII_EMAIL, "ops@example.com", PII_CONTACT, PII_PHONE):
        assert personal not in (audit.before_state or "")
        assert personal not in (audit.after_state or "")


def test_editing_only_personal_fields_records_names_not_values(client, app, admin) -> None:
    created = new_customer(client, admin)

    response = client.patch(
        f"{CUSTOMERS}/{created['id']}",
        json={"contact_name": PII_CONTACT, "phone": PII_PHONE},
        headers=admin,
    )

    assert response.status_code == 200
    [audit] = audits(app, AuditAction.CUSTOMER_UPDATE)
    assert json.loads(audit.after_state or "{}")["changed_fields"] == ["contact_name", "phone"]
    for personal in (PII_CONTACT, PII_PHONE, "ops@example.com"):
        assert personal not in (audit.before_state or "")
        assert personal not in (audit.after_state or "")


def test_blank_optional_fields_clear_them_on_edit(client, admin) -> None:
    created = new_customer(client, admin, contact_name="Someone", phone="123")

    response = client.patch(
        f"{CUSTOMERS}/{created['id']}", json={"contact_name": "  ", "phone": None}, headers=admin
    )

    assert response.status_code == 200
    assert (response.json()["data"]["contact_name"], response.json()["data"]["phone"]) == (
        None,
        None,
    )


def test_an_edit_that_changes_nothing_writes_nothing(client, app, admin) -> None:
    created = new_customer(client, admin, company_name="Same Name")
    before, stored = row_counts(app), stored_tenant(app, created["id"])

    response = client.patch(
        f"{CUSTOMERS}/{created['id']}",
        json={"company_name": " Same Name ", "email": "ops@example.com"},
        headers=admin,
    )

    assert response.status_code == 200
    assert response.json()["data"] == created
    assert row_counts(app) == before
    assert stored_tenant(app, created["id"]) == stored
    assert audits(app, AuditAction.CUSTOMER_UPDATE) == []


@pytest.mark.parametrize(
    "body",
    [
        {"billing_status": "ACTIVE"},
        {"status_version": 5},
        {"public_id": "00000000-0000-4000-8000-000000000000"},
        {"id": "00000000-0000-4000-8000-000000000000"},
        {"tenant_id": 1},
        {"low_balance_threshold": "10.00000000"},
        {"balance": "100.00000000"},
        {"company_name": "Fine", "billing_status": "ACTIVE"},
        {"company_name": "Fine", "status_version": 5},
        {"company_name": "Fine", "public_id": "00000000-0000-4000-8000-000000000000"},
        {},
        {"company_name": None},
        {"email": None},
        {"company_name": "   "},
        {"company_name": "x" * 256},
        {"email": "not-an-email"},
        {"email": "a" * 310 + "@example.com"},
        {"contact_name": "x" * 256},
        {"phone": "1" * 33},
    ],
    ids=[
        "billing_status",
        "status_version",
        "public_id",
        "id",
        "tenant_id",
        "low_balance_threshold",
        "balance",
        "valid+billing_status",
        "valid+status_version",
        "valid+public_id",
        "empty",
        "company-null",
        "email-null",
        "company-blank",
        "company-256",
        "email-format",
        "email-length",
        "contact-256",
        "phone-33",
    ],
)
def test_invalid_edit_bodies_are_rejected_and_write_nothing(client, app, admin, body: dict) -> None:
    """extra="forbid"：计费状态、状态版本、public_id 都不能经这里改。"""
    created = new_customer(client, admin)
    before, stored = row_counts(app), stored_tenant(app, created["id"])

    response = client.patch(f"{CUSTOMERS}/{created['id']}", json=body, headers=admin)

    assert (response.status_code, error_code(response)) == (422, "VALIDATION_ERROR")
    assert row_counts(app) == before
    assert stored_tenant(app, created["id"]) == stored


@pytest.mark.parametrize(
    "body",
    [
        {"account_status": "DISABLED"},
        {"account_status": "ENABLED"},
        {"company_name": "Fine", "account_status": "DISABLED"},
    ],
    ids=["disabled", "enabled", "valid+disabled"],
)
def test_patch_refuses_account_status(client, app, admin, body: dict) -> None:
    """AIH-TASK-020 设计 §2「客户对象」：账户状态只走专用接口，PATCH 仍是 422。"""
    created = new_customer(client, admin)
    before, stored = row_counts(app), stored_tenant(app, created["id"])

    response = client.patch(f"{CUSTOMERS}/{created['id']}", json=body, headers=admin)

    assert (response.status_code, error_code(response)) == (422, "VALIDATION_ERROR")
    assert row_counts(app) == before
    assert stored_tenant(app, created["id"]) == stored
    assert stored["account_status"] == "ENABLED"


def test_an_edit_does_not_leak_personal_data_into_a_validation_error(client, admin) -> None:
    created = new_customer(client, admin)

    response = client.patch(
        f"{CUSTOMERS}/{created['id']}",
        json={"email": PII_EMAIL, "phone": PII_PHONE + "x" * 40},
        headers=admin,
    )

    assert response.status_code == 422
    assert PII_EMAIL not in response.text
    assert PII_PHONE not in response.text


# --- 项目 -----------------------------------------------------------------------


def test_an_admin_creates_a_project_under_a_customer(client, app, admin, admin_id) -> None:
    customer = new_customer(client, admin)
    before = row_counts(app)

    response = client.post(
        f"{CUSTOMERS}/{customer['id']}/projects",
        json={"name": "  Chatbot  ", "description": ""},
        headers=admin,
    )

    assert response.status_code == 201
    project = response.json()["data"]
    assert set(project) == PROJECT_FIELDS
    assert str(uuid.UUID(project["id"])) == project["id"]
    assert (project["name"], project["description"]) == ("Chatbot", None)
    # 新项目是 ENABLED、没有地址（AIH-TASK-050）。
    assert (project["integration_status"], project["status_webhook_configured"]) == (
        "ENABLED",
        False,
    )
    assert row_counts(app) == {
        **before,
        "projects": before["projects"] + 1,
        "audit_logs": before["audit_logs"] + 1,
    }
    [audit] = audits(app, AuditAction.PROJECT_CREATE)
    assert (audit.actor_user_id, audit.actor_role) == (admin_id, "ADMIN")
    assert (audit.entity_type, audit.entity_id) == ("project", project["id"])
    assert json.loads(audit.after_state or "{}") == {
        "public_id": project["id"],
        "name": "Chatbot",
        "tenant_public_id": customer["id"],
    }


def test_projects_are_paged_oldest_first(client, admin) -> None:
    customer_id = new_customer(client, admin)["id"]
    url = f"{CUSTOMERS}/{customer_id}/projects"
    created = [new_project(client, admin, customer_id, name=f"P{n}")["id"] for n in range(3)]

    first = client.get(url, params={"page": 1, "page_size": 2}, headers=admin).json()["data"]
    second = client.get(url, params={"page": 2, "page_size": 2}, headers=admin).json()["data"]

    assert [item["id"] for item in first["items"]] == created[:2]
    assert [item["id"] for item in second["items"]] == created[2:]
    assert first["total"] == second["total"] == 3
    assert all(set(item) == PROJECT_FIELDS for item in first["items"] + second["items"])


def test_a_project_for_an_unknown_customer_is_404_and_writes_nothing(client, app, admin) -> None:
    """设计审查 v3 的建议。"""
    new_customer(client, admin)
    before = row_counts(app)

    response = client.post(
        f"{CUSTOMERS}/{uuid.uuid4()}/projects", json={"name": "Orphan"}, headers=admin
    )

    assert (response.status_code, error_code(response)) == (404, "CUSTOMER_NOT_FOUND")
    assert row_counts(app) == before


# --- 租户隔离 -------------------------------------------------------------------


def test_projects_are_listed_only_under_their_own_customer(client, admin) -> None:
    first = new_customer(client, admin, company_name="First Sdn Bhd")["id"]
    second = new_customer(client, admin, company_name="Second Sdn Bhd")["id"]
    theirs = new_project(client, admin, first, name="First's project")["id"]
    mine = new_project(client, admin, second, name="Second's project")["id"]

    listed = client.get(f"{CUSTOMERS}/{second}/projects", headers=admin).json()["data"]

    assert [item["id"] for item in listed["items"]] == [mine]
    assert listed["total"] == 1
    assert theirs not in json.dumps(listed)


def test_unknown_ids_are_indistinguishable_404s(client, app, admin) -> None:
    """不存在的 public_id、别的实体的 public_id、内部自增 id：同一个 404，同一个错误体。"""
    customer_id = new_customer(client, admin)["id"]
    project_id = new_project(client, admin, customer_id)["id"]
    before = row_counts(app)

    responses = []
    for unknown in (str(uuid.uuid4()), project_id, "1"):
        responses += [
            client.get(f"{CUSTOMERS}/{unknown}", headers=admin),
            client.get(f"{CUSTOMERS}/{unknown}/projects", headers=admin),
            client.post(f"{CUSTOMERS}/{unknown}/projects", json={"name": "x"}, headers=admin),
            client.patch(f"{CUSTOMERS}/{unknown}", json={"company_name": "x"}, headers=admin),
        ]

    assert {response.status_code for response in responses} == {404}
    assert {error_code(response) for response in responses} == {"CUSTOMER_NOT_FOUND"}
    assert len({json.dumps(response.json()["error"]) for response in responses}) == 1
    assert row_counts(app) == before


# --- 金额与重放 -----------------------------------------------------------------


def test_the_balance_is_the_same_eight_place_string_on_post_and_get(client, admin) -> None:
    """INV-10：字符串，不是数字，也不是 `"0"`；POST 与 GET 一致。"""
    created = new_customer(client, admin)

    response = client.get(f"{CUSTOMERS}/{created['id']}", headers=admin)

    assert response.status_code == 200
    fetched = response.json()["data"]
    for wallet in (created["wallet"], fetched["wallet"]):
        assert isinstance(wallet["balance"], str)
        assert wallet["balance"] == "0.00000000"
    # 整个详情逐字相同（时刻截到整秒，见 app/services/customers.py 的 `_now`）。
    assert fetched == created


def test_posting_the_same_body_twice_makes_two_customers(client, app, admin) -> None:
    """设计 §4 明确接受的行为：不设幂等键，重复提交得到两个完整的客户。"""
    body = {"company_name": "Acme Sdn Bhd", "email": "ops@example.com"}

    first = client.post(CUSTOMERS, json=body, headers=admin).json()["data"]
    second = client.post(CUSTOMERS, json=body, headers=admin).json()["data"]

    assert first["id"] != second["id"]
    assert row_counts(app) == {**NO_ROWS, "tenants": 2, "wallets": 2, "audit_logs": 2}
    for customer_id in (first["id"], second["id"]):
        fetched = client.get(f"{CUSTOMERS}/{customer_id}", headers=admin).json()["data"]
        assert fetched["wallet"] == {"currency": "MYR", "balance": "0.00000000", "version": 0}


# --- 日志不含个人数据（REQ-PRIV-001） -------------------------------------------

PII_EMAIL = "pii-probe-7f3a@example.com"
PII_CONTACT = "Zebulon Quixote Harrington"
PII_PHONE = "+60 3-7788 9911"


def test_a_database_failure_does_not_log_personal_data(tmp_path) -> None:
    """数据库在 INSERT 时失败，全局处理器记下异常 —— 但异常文本里没有 SQL 参数。

    引擎由 `create_database_engine` 建（`create_app` 用的就是它，与生产同一个工厂），
    所以这一条验的是生产配置，不是测试里另配的引擎。
    """
    database = tmp_path / "billing.db"
    url = f"sqlite+pysqlite:///{database.as_posix()}"
    application = create_app(settings_for(tmp_path, database_url=url))
    engine = application.state.engine
    assert engine is not None
    Base.metadata.create_all(engine)
    headers = token_for(application, make_user(application))
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE tenants"))

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        response = TestClient(application, raise_server_exceptions=False).post(
            CUSTOMERS,
            json={
                "company_name": "Probe Sdn Bhd",
                "email": PII_EMAIL,
                "contact_name": PII_CONTACT,
                "phone": PII_PHONE,
            },
            headers=headers,
        )
    finally:
        root.removeHandler(handler)

    try:
        assert (response.status_code, error_code(response)) == (500, "INTERNAL_ERROR")
        logged = stream.getvalue()
        # 这次的异常确实进了日志 —— 否则下面几条是在空字符串上空转。
        assert "no such table: tenants" in logged
        assert "SQL parameters hidden" in logged
        for personal in (PII_EMAIL, PII_CONTACT, PII_PHONE):
            assert personal not in logged
            assert personal not in response.text
        # 库里没有新行（`tenants` 表已经删了，其余三张都是空的）。
        with application.state.session_factory() as session:
            counts = [count_rows(session, model) for model in (Wallet, Project, AuditLog)]
        assert counts == [0, 0, 0]
    finally:
        engine.dispose()
