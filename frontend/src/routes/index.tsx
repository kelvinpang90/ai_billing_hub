/**
 * 路由表。
 *
 * 目前有落地页、认证相关的三页、客户门户接受邀请页（AIH-TASK-092）、管理端客户管理（AIH-TASK-015）、管理端审计日志（AIH-TASK-023）、
 * 管理端 AI 目录（AIH-TASK-035）、管理端供应商价格与汇率（AIH-TASK-036）、管理端定价规则与试算
 * （AIH-TASK-037）、管理端用量事件与重新入队（AIH-TASK-038）、管理端用量分析（AIH-TASK-074）、管理端钱包核对（AIH-TASK-135）、
 * 管理端月度对账单（AIH-TASK-161）、管理端支付列表（AIH-TASK-184）与详情（AIH-TASK-185）、管理端支付设置（AIH-TASK-194）、
 * 管理端供应商成本对账（AIH-TASK-246）、管理端 Rebill 列表与详情（AIH-TASK-257）与新建（AIH-TASK-260）、
 * 客户门户首页（AIH-TASK-096，管理端与门户按 `RequireRole` 分流）、客户门户钱包页（AIH-TASK-100）、客户门户用量页
 * （AIH-TASK-105）、客户门户会话页（AIH-TASK-123）、客户门户对账单页（AIH-TASK-162）、客户门户通知页（AIH-TASK-128）、
 * 客户门户充值页（AIH-TASK-192）、客户门户支付历史页与付款结果页（AIH-TASK-193）与兜底页。
 * **不预建 spec §101 列的其余 feature 目录** —— 空目录会让人以为「那块已经开工了」，
 * 和 runbook 不预留空标题是同一条道理。每个 feature 在它自己那个 Phase 落地时再建。
 *
 * ⚠️ 页面组件走 `lazy()` 动态引入（T0.10）。实测数字记在
 * [perf-baseline.md](../../../docs/perf-baseline.md)。
 */

import { Spin } from "antd";
import { Suspense, lazy } from "react";
import { Route, Routes } from "react-router";

import { ROLE_ADMIN, ROLE_ADMIN_READONLY, ROLE_CUSTOMER, type Role } from "../api/auth";
import { AppLayout } from "../layouts/AppLayout";
import { PortalLayout } from "../layouts/PortalLayout";
import { RequireAuth } from "./RequireAuth";
import { RequireRole } from "./RequireRole";
import { RouteErrorBoundary } from "./RouteErrorBoundary";
import { ROUTES } from "./paths";

// ⚠️ 这几个模块都是**具名导出**，`lazy()` 要的是 `{ default }`，所以每条都要
// 转一次。忘了转的报错是「Element type is invalid」—— 一句指不回文件的话。
const LoginPage = lazy(() =>
  import("../features/auth/LoginPage").then((m) => ({ default: m.LoginPage })),
);
const ForgotPasswordPage = lazy(() =>
  import("../features/auth/ForgotPasswordPage").then((m) => ({ default: m.ForgotPasswordPage })),
);
const ResetPasswordPage = lazy(() =>
  import("../features/auth/ResetPasswordPage").then((m) => ({ default: m.ResetPasswordPage })),
);
const AcceptInvitationPage = lazy(() =>
  import("../features/auth/AcceptInvitationPage").then((m) => ({
    default: m.AcceptInvitationPage,
  })),
);
const DashboardPage = lazy(() =>
  import("../features/dashboard/DashboardPage").then((m) => ({ default: m.DashboardPage })),
);
const CustomerListPage = lazy(() =>
  import("../features/customers/CustomerListPage").then((m) => ({ default: m.CustomerListPage })),
);
const CustomerCreatePage = lazy(() =>
  import("../features/customers/CustomerForm").then((m) => ({ default: m.CustomerCreatePage })),
);
const CustomerDetailPage = lazy(() =>
  import("../features/customers/CustomerDetailPage").then((m) => ({
    default: m.CustomerDetailPage,
  })),
);
const AuditLogPage = lazy(() =>
  import("../features/audit/AuditLogPage").then((m) => ({ default: m.AuditLogPage })),
);
const ProvidersPage = lazy(() =>
  import("../features/catalog/ProvidersPage").then((m) => ({ default: m.ProvidersPage })),
);
const ProviderDetailPage = lazy(() =>
  import("../features/catalog/ProviderDetailPage").then((m) => ({
    default: m.ProviderDetailPage,
  })),
);
const MeterTypesPage = lazy(() =>
  import("../features/catalog/MeterTypesPage").then((m) => ({ default: m.MeterTypesPage })),
);
const ProviderPricesPage = lazy(() =>
  import("../features/pricing/ProviderPricesPage").then((m) => ({ default: m.ProviderPricesPage })),
);
const ProviderPriceDetailPage = lazy(() =>
  import("../features/pricing/ProviderPriceDetailPage").then((m) => ({
    default: m.ProviderPriceDetailPage,
  })),
);
const FxRatesPage = lazy(() =>
  import("../features/fx/FxRatesPage").then((m) => ({ default: m.FxRatesPage })),
);
const ProviderCostsPage = lazy(() =>
  import("../features/providerCosts/ProviderCostsPage").then((m) => ({ default: m.ProviderCostsPage })),
);
const PricingRulesPage = lazy(() =>
  import("../features/pricing/PricingRulesPage").then((m) => ({ default: m.PricingRulesPage })),
);
const PricingRuleDetailPage = lazy(() =>
  import("../features/pricing/PricingRuleDetailPage").then((m) => ({
    default: m.PricingRuleDetailPage,
  })),
);
const PricingPreviewPage = lazy(() =>
  import("../features/pricing/PricingPreviewPage").then((m) => ({ default: m.PricingPreviewPage })),
);
const UsageEventsPage = lazy(() =>
  import("../features/usage/UsageEventsPage").then((m) => ({ default: m.UsageEventsPage })),
);
const UsageEventDetailPage = lazy(() =>
  import("../features/usage/UsageEventDetailPage").then((m) => ({
    default: m.UsageEventDetailPage,
  })),
);
const UsageAnalyticsPage = lazy(() =>
  import("../features/usage/UsageAnalyticsPage").then((m) => ({ default: m.UsageAnalyticsPage })),
);
const RebillsPage = lazy(() =>
  import("../features/rebills/RebillsPage").then((m) => ({ default: m.RebillsPage })),
);
const NewRebillPage = lazy(() =>
  import("../features/rebills/NewRebillPage").then((m) => ({ default: m.NewRebillPage })),
);
const RebillDetailPage = lazy(() =>
  import("../features/rebills/RebillDetailPage").then((m) => ({ default: m.RebillDetailPage })),
);
const WalletReconciliationPage = lazy(() =>
  import("../features/wallet/WalletReconciliationPage").then((m) => ({
    default: m.WalletReconciliationPage,
  })),
);
const StatementsPage = lazy(() =>
  import("../features/statements/StatementsPage").then((m) => ({ default: m.StatementsPage })),
);
const PaymentsPage = lazy(() =>
  import("../features/payments/PaymentsPage").then((m) => ({ default: m.PaymentsPage })),
);
const PaymentDetailPage = lazy(() =>
  import("../features/payments/PaymentDetailPage").then((m) => ({ default: m.PaymentDetailPage })),
);
const PaymentSettingsPage = lazy(() =>
  import("../features/payments/PaymentSettingsPage").then((m) => ({ default: m.PaymentSettingsPage })),
);
const PortalHomePage = lazy(() =>
  import("../features/portal/PortalHomePage").then((m) => ({ default: m.PortalHomePage })),
);
const WalletPage = lazy(() =>
  import("../features/portal/WalletPage").then((m) => ({ default: m.WalletPage })),
);
const UsagePage = lazy(() =>
  import("../features/portal/UsagePage").then((m) => ({ default: m.UsagePage })),
);
const ConversationsPage = lazy(() =>
  import("../features/portal/ConversationsPage").then((m) => ({ default: m.ConversationsPage })),
);
const PortalStatementsPage = lazy(() =>
  import("../features/portal/StatementsPage").then((m) => ({ default: m.StatementsPage })),
);
const NotificationsPage = lazy(() =>
  import("../features/portal/NotificationsPage").then((m) => ({ default: m.NotificationsPage })),
);
const TopupPage = lazy(() =>
  import("../features/portal/TopupPage").then((m) => ({ default: m.TopupPage })),
);
const PaymentsHistoryPage = lazy(() =>
  import("../features/portal/PaymentsHistoryPage").then((m) => ({ default: m.PaymentsHistoryPage })),
);
const PaymentResultPage = lazy(() =>
  import("../features/portal/PaymentResultPage").then((m) => ({ default: m.PaymentResultPage })),
);
const NotFoundPage = lazy(() =>
  import("./NotFoundPage").then((m) => ({ default: m.NotFoundPage })),
);

/** 进得了管理端外壳的角色：ADMIN 与只读管理员（设计 AIH-TASK-274 §2「前端」）。 */
const ADMIN_SHELL_ROLES: readonly Role[] = [ROLE_ADMIN, ROLE_ADMIN_READONLY];
/** 进得了门户外壳的角色：只有 CUSTOMER。 */
const PORTAL_SHELL_ROLES: readonly Role[] = [ROLE_CUSTOMER];

/** 页面分片还在下载时显示的东西。与 `RequireAuth` 的等待态刻意长得一样。 */
function RouteFallback() {
  return (
    <div style={{ display: "flex", justifyContent: "center", paddingTop: 96 }}>
      <Spin size="large" />
    </div>
  );
}

export function AppRoutes() {
  return (
    // ⚠️ 错误边界在 `Suspense` **外面**：它要接住的正是「分片加载失败」，而那
    // 表现为 `lazy()` 的 Promise 被拒 —— Suspense 自己不处理拒绝，只处理挂起。
    // 少了它，一次发版就能让所有开着旧标签页的用户看到一片空白（见该文件注释）。
    <RouteErrorBoundary>
      {/* ⚠️ `Suspense` 放在 `Routes` **外面**。放进每个 element 里的话，切换路由时
          旧页面会先被卸载、再等新分片 —— 中间那一下是整页空白，不是一个转圈。 */}
      <Suspense fallback={<RouteFallback />}>
        <Routes>
          {/* 登录页在守卫**外面** —— 放进去就成了「要先登录才能登录」。
              忘记 / 重置密码同理，而且更硬：走到这两页的人按定义就是进不去的那些人。
              ⚠️ 它们必须在守卫外面**显式登记**。少了这两条，重置邮件里的链接会落到
              守卫里的 `*` 兜底上，被当成未登录直接重定向去登录页 —— 用户点开链接
              看到的是一张登录表单，而他来这儿正是因为登不进去。
              接受邀请页（AIH-TASK-092）同理且更硬：点邀请链接的客户账号还是 `INVITED`，**根本没有
              可用的密码**，被送去登录页就是一条死链（设计 AIH-TASK-089 §8）。它也必须在守卫外面
              显式登记，而且要先于任何能发出邀请的代码上线。 */}
          <Route path={ROUTES.login} element={<LoginPage />} />
          <Route path={ROUTES.forgotPassword} element={<ForgotPasswordPage />} />
          <Route path={ROUTES.resetPassword} element={<ResetPasswordPage />} />
          <Route path={ROUTES.acceptInvitation} element={<AcceptInvitationPage />} />
          <Route element={<RequireAuth />}>
            {/* 管理端只给 ADMIN 与 ADMIN_READONLY；CUSTOMER 走到这里（包括兜底的 `*`）被转到门户首页（AIH-TASK-096）。 */}
            <Route element={<RequireRole roles={ADMIN_SHELL_ROLES} />}>
              <Route element={<AppLayout />}>
                <Route path={ROUTES.dashboard} element={<DashboardPage />} />
                <Route path={ROUTES.customers} element={<CustomerListPage />} />
                <Route path={ROUTES.customerCreate} element={<CustomerCreatePage />} />
                <Route path={ROUTES.customerDetail} element={<CustomerDetailPage />} />
                <Route path={ROUTES.audit} element={<AuditLogPage />} />
                <Route path={ROUTES.catalogProviders} element={<ProvidersPage />} />
                <Route path={ROUTES.catalogProviderDetail} element={<ProviderDetailPage />} />
                <Route path={ROUTES.catalogMeterTypes} element={<MeterTypesPage />} />
                <Route path={ROUTES.providerPrices} element={<ProviderPricesPage />} />
                <Route path={ROUTES.providerPriceDetail} element={<ProviderPriceDetailPage />} />
                <Route path={ROUTES.fxRates} element={<FxRatesPage />} />
                <Route path={ROUTES.providerCosts} element={<ProviderCostsPage />} />
                <Route path={ROUTES.pricingRules} element={<PricingRulesPage />} />
                <Route path={ROUTES.pricingRuleDetail} element={<PricingRuleDetailPage />} />
                <Route path={ROUTES.pricingPreview} element={<PricingPreviewPage />} />
                <Route path={ROUTES.usageEvents} element={<UsageEventsPage />} />
                <Route path={ROUTES.usageEventDetail} element={<UsageEventDetailPage />} />
                <Route path={ROUTES.usageAnalytics} element={<UsageAnalyticsPage />} />
                <Route path={ROUTES.rebills} element={<RebillsPage />} />
                {/* 静态段 `new` 先于 `:rebillId` 登记（react-router 本来也按具体程度优先匹配）。 */}
                <Route path={ROUTES.rebillCreate} element={<NewRebillPage />} />
                <Route path={ROUTES.rebillDetail} element={<RebillDetailPage />} />
                <Route path={ROUTES.walletReconciliation} element={<WalletReconciliationPage />} />
                <Route path={ROUTES.statements} element={<StatementsPage />} />
                <Route path={ROUTES.payments} element={<PaymentsPage />} />
                <Route path={ROUTES.paymentDetail} element={<PaymentDetailPage />} />
                <Route path={ROUTES.paymentSettings} element={<PaymentSettingsPage />} />
                <Route path="*" element={<NotFoundPage />} />
              </Route>
            </Route>
            {/* 客户门户只给 CUSTOMER；ADMIN 与 ADMIN_READONLY 走到这里被转回管理端首页。外壳是自己的 `PortalLayout`，
                不带任何管理端菜单。 */}
            <Route element={<RequireRole roles={PORTAL_SHELL_ROLES} />}>
              <Route element={<PortalLayout />}>
                <Route path={ROUTES.portalHome} element={<PortalHomePage />} />
                <Route path={ROUTES.portalWallet} element={<WalletPage />} />
                <Route path={ROUTES.portalUsage} element={<UsagePage />} />
                <Route path={ROUTES.portalConversations} element={<ConversationsPage />} />
                <Route path={ROUTES.portalStatements} element={<PortalStatementsPage />} />
                <Route path={ROUTES.portalNotifications} element={<NotificationsPage />} />
                <Route path={ROUTES.portalTopup} element={<TopupPage />} />
                <Route path={ROUTES.portalPayments} element={<PaymentsHistoryPage />} />
                <Route path={ROUTES.portalPaymentResult} element={<PaymentResultPage />} />
              </Route>
            </Route>
          </Route>
        </Routes>
      </Suspense>
    </RouteErrorBoundary>
  );
}
