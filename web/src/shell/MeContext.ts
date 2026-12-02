import { createContext, useContext } from "react";
import type { Me } from "../api/types";

/** The signed-in user (api.me()) for every page inside the shell. */
export const MeContext = createContext<Me | null>(null);

export function useCurrentUser(): Me {
  const me = useContext(MeContext);
  if (!me) throw new Error("useCurrentUser outside the app shell");
  return me;
}
