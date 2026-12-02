/**
 * Writes are paused while the database's maintenance flag is on (design 9). The shell sets this
 * from api.me() and api.data_freshness(); the API client refuses write calls while it is set,
 * and screens disable their write controls with useWritesPaused().
 */
import { useSyncExternalStore } from "react";

let paused = false;
const listeners = new Set<() => void>();

export const writeGate = {
  isPaused: (): boolean => paused,
  set(value: boolean): void {
    if (value === paused) return;
    paused = value;
    listeners.forEach((l) => l());
  },
  subscribe(listener: () => void): () => void {
    listeners.add(listener);
    return () => listeners.delete(listener);
  },
};

export function useWritesPaused(): boolean {
  return useSyncExternalStore(writeGate.subscribe, writeGate.isPaused, writeGate.isPaused);
}
