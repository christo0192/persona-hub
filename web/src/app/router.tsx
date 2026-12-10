/**
 * Routes. Each screen is its own lazily loaded chunk: a page module exports `Component`
 * (React Router's `lazy` convention). To add a screen, replace a ComingLater element with
 *   lazy: () => import("../pages/leads/LeadsPage"),
 * and wrap role-limited screens in <RequireArea area="admin|ops"> inside the page.
 */
import { createBrowserRouter, replace, type RouteObject } from "react-router-dom";
import { myLeadsTarget } from "../lib/leadsLink";
import { NotFoundPage } from "../pages/NotFoundPage";
import { RootRoute } from "../pages/RootRoute";
import { RouteErrorPage } from "../pages/RouteErrorPage";
import { SignInPage } from "../pages/SignInPage";

export const routes: RouteObject[] = [
  { path: "/signin", element: <SignInPage />, errorElement: <RouteErrorPage /> },
  {
    path: "/",
    element: <RootRoute />,
    errorElement: <RouteErrorPage />,
    children: [
      {
        // Errors inside a page render here, inside the shell.
        errorElement: <RouteErrorPage />,
        children: [
          { index: true, lazy: () => import("../pages/home/HomePage") },
          // My leads is now Leads with the four working statuses checked; old links keep their filters.
          // replace, not redirect: Back must not land on /my-leads and bounce forward again.
          { path: "my-leads", loader: ({ request }) => replace(myLeadsTarget(new URL(request.url).search)) },
          { path: "leads", lazy: () => import("../pages/leads/LeadsPage") },
          { path: "leads/:leadId", lazy: () => import("../pages/lead/LeadPage") },
          { path: "personas", lazy: () => import("../pages/personas/PersonasPage") },
          { path: "personas/:pid", lazy: () => import("../pages/personas/PersonaPage") },
          { path: "calls", lazy: () => import("../pages/calls/RecentCallsPage") },
          { path: "calls/:callId", lazy: () => import("../pages/calls/RecentCallsPage") },
          { path: "search", lazy: () => import("../pages/search/SearchPage") },
          // Admin and Ops wrap themselves in <RequireArea> (pages/admin, pages/ops).
          { path: "admin", lazy: () => import("../pages/admin/AdminPage") },
          { path: "ops", lazy: () => import("../pages/ops/OpsPage") },
          { path: "*", element: <NotFoundPage /> },
        ],
      },
    ],
  },
];

/** React Router v7 behaviour, opted into now so the upgrade changes nothing. */
export const ROUTER_FUTURE = {
  v7_relativeSplatPath: true,
  v7_fetcherPersist: true,
  v7_normalizeFormMethod: true,
  v7_skipActionErrorRevalidation: true,
} as const;

export function createRouter() {
  return createBrowserRouter(routes, { future: ROUTER_FUTURE });
}
