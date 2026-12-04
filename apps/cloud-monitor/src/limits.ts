/** Per-invocation reservations count coordination and failure paths before I/O. */
import { z } from 'zod';
import { MonitorError, timestamp } from './models';

export class Permit {
  private remaining: number;
  private closed = false;
  constructor(private readonly owner: Budget, count: number) { this.remaining=count; }
  extend(count: number): boolean {
    if(this.closed || !this.owner.hold(count))return false;
    this.remaining+=count; return true;
  }
  use(): void {
    if(this.closed || this.remaining<1)throw new MonitorError('request_budget');
    this.remaining--;this.owner.consume();
  }
  release(): void { if(!this.closed){this.owner.unhold(this.remaining);this.remaining=0;this.closed=true;} }
}
export class Budget {
  used = 0; bytes = 0; peakConcurrent = 0;
  private held = 0; private active = 0;
  private ceiling:number;
  constructor(readonly limit = 20, readonly byteLimit = 2*1024*1024) {
    if(!Number.isSafeInteger(limit)||limit<1||limit>20||!Number.isSafeInteger(byteLimit)||byteLimit<1)throw new MonitorError('invalid_budget');
    this.ceiling=limit;
  }
  hold(count: number): boolean {
    if(!Number.isSafeInteger(count)||count<0||this.used+this.held+count>this.ceiling)return false;
    this.held+=count;return true;
  }
  reserve(count: number): Permit | undefined { return this.hold(count)?new Permit(this,count):undefined; }
  restrict(total:number):void {if(!Number.isSafeInteger(total)||total<0)throw new MonitorError('invalid_budget');this.ceiling=Math.min(this.ceiling,total);}
  consume(): void { this.held--;this.used++; }
  unhold(count: number): void {this.held-=count;}
  addBytes(count: number): void {this.bytes+=count;if(this.bytes>this.byteLimit)throw new MonitorError('response_budget');}
  async external<T>(permit: Permit, work: () => Promise<T>): Promise<T> {
    if(this.active>=4)throw new MonitorError('concurrency_budget');
    permit.use();this.active++;this.peakConcurrent=Math.max(this.peakConcurrent,this.active);
    try{return await work();}finally{this.active--;}
  }
}
const capacitySchema=z.strictObject({observed_at:timestamp,database_bytes:z.number().int().nonnegative(),database_limit_bytes:z.number().int().positive(),
  egress_bytes:z.number().int().nonnegative(),egress_limit_bytes:z.number().int().positive(),remaining_requests:z.number().int().nonnegative()});
export function capacityState(value: unknown, now: Date): 'normal'|'warning'|'throttled'|'stopped'|'unknown' {
  const parsed=capacitySchema.safeParse(value);if(!parsed.success)return 'unknown';const data=parsed.data;
  const age=now.getTime()-Date.parse(data.observed_at);if(age>3600000 || age< -30000)return 'unknown';
  const ratio=Math.max(data.database_bytes/data.database_limit_bytes,data.egress_bytes/data.egress_limit_bytes);
  if(data.remaining_requests<1||ratio>=.9)return 'stopped';if(ratio>=.8)return 'throttled';if(ratio>=.7)return 'warning';return 'normal';
}
