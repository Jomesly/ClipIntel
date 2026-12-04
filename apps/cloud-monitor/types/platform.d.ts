/** Minimal native interface, not proof of actual Workers runtime compatibility. */
interface ClipIntelScheduledEvent { scheduledTime: number; }
interface ClipIntelExecutionContext { waitUntil(promise: Promise<unknown>): void; }
