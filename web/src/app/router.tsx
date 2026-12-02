/**
 * Routes. Each screen is its own lazily loaded chunk: a page module exports `Component`
 * (React Router's `lazy` convention). To add a screen, replace a ComingLater element with
 *   lazy: () => import("../pages/leads/LeadsPage"),
 * and wrap role-limited screens in <RequireArea area="admin|ops"> inside the page.
 */
import { createBrowserRouter, type RouteObject } from "react-router-dom";
import { ComingLater } from "../pages/ComingLater";
import { NotFoundPage } from "../pages/NotFoundPage";
import { RequireArea } from "../pages/RequireArea";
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
          { path: "my-leads", element: <ComingLater title="My leads" /> },
          { path: "leads", element: <ComingLater title="Leads" /> },
          { path: "leads/:leadId", element: <ComingLater title="Lead" /> },
          { path: "personas", element: <ComingLater title="Personas" /> },
          { path: "personas/:pid", element: <ComingLater title="Persona" /> },
          { path: "calls", element: <ComingLater title="Recent calls" /> },
          { path: "calls/:callId", element: <ComingLater title="Call" /> },
          { path: "search", element: <ComingLater title="Search" /> },
          {
            path: "admin",
            element: (
              <RequireArea area="admin">
                <ComingLater title="Admin" />
              </RequireArea>
            ),
          },
          {
            path: "ops",
            element: (
              <RequireArea area="ops">
                <ComingLater title="Ops" />
              </RequireArea>
            ),
          },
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
