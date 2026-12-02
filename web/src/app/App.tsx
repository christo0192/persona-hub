import { useEffect, useRef, useState } from "react";
import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import { RouterProvider } from "react-router-dom";
import { AuthProvider } from "../auth/AuthProvider";
import type { AuthClient } from "../auth/types";
import { createRouter } from "./router";

/** Providers and the router. A change of signed-in user clears every cached answer. */
export function App({ auth, queryClient }: { auth: AuthClient; queryClient: QueryClient }) {
  const [router] = useState(createRouter);
  const lastUser = useRef<string | null | undefined>(undefined);

  useEffect(
    () =>
      auth.onChange((session) => {
        const id = session?.user.id ?? null;
        if (lastUser.current !== undefined && lastUser.current !== id) queryClient.clear();
        lastUser.current = id;
      }),
    [auth, queryClient],
  );

  return (
    <QueryClientProvider client={queryClient}>
      <AuthProvider client={auth}>
        <RouterProvider router={router} future={{ v7_startTransition: true }} />
      </AuthProvider>
    </QueryClientProvider>
  );
}
