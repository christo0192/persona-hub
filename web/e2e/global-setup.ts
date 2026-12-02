import { stackEnv } from "./stack";

/** Fails early, with the command to run, when the dev stack is not up. */
export default async function globalSetup(): Promise<void> {
  const { url } = stackEnv();
  try {
    const r = await fetch(`${url}/dev-auth/health`);
    if (!r.ok) throw new Error(String(r.status));
  } catch (e) {
    throw new Error(
      `The dev stack is not answering at ${url} (${String(e)}). Start it from the repository root: python tools/devstack/devstack.py start`,
    );
  }
}
