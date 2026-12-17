import { describe, expect, it } from 'vitest';
import { BroadcastBus } from '../os/BroadcastBus';

const flushMicrotasks = () => new Promise<void>((resolve) => setTimeout(resolve, 0));

describe('BroadcastBus delivery', () => {
  it('does not deliver a queued broadcast to a receiver unregistered before delivery', async () => {
    const calls: string[] = [];
    const unregister = BroadcastBus.registerReceiver('test.action.UNREGISTER_BEFORE_DELIVERY', (intent) => {
      calls.push(intent.action);
    });

    BroadcastBus.sendBroadcast({ action: 'test.action.UNREGISTER_BEFORE_DELIVERY' });
    unregister();
    await flushMicrotasks();

    expect(calls).toEqual([]);
  });

  it('still delivers queued broadcasts to receivers that stay registered', async () => {
    const calls: string[] = [];
    const unregister = BroadcastBus.registerReceiver('test.action.STAYS_REGISTERED', (intent) => {
      calls.push(intent.action);
    });

    BroadcastBus.sendBroadcast({ action: 'test.action.STAYS_REGISTERED' });
    await flushMicrotasks();
    unregister();

    expect(calls).toEqual(['test.action.STAYS_REGISTERED']);
  });

  it('skips the rest of a queued batch once a receiver unregisters during delivery', async () => {
    const calls: number[] = [];
    let unregister = () => {};
    unregister = BroadcastBus.registerReceiver('test.action.UNREGISTER_DURING_DELIVERY', () => {
      calls.push(calls.length);
      unregister();
    });

    BroadcastBus.sendBroadcast({ action: 'test.action.UNREGISTER_DURING_DELIVERY' });
    BroadcastBus.sendBroadcast({ action: 'test.action.UNREGISTER_DURING_DELIVERY' });
    await flushMicrotasks();

    expect(calls).toEqual([0]);
  });
});
