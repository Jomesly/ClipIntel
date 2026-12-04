import {afterEach,expect,it,vi} from 'vitest';
import {request,session,clearSession} from '../features/creators/api';

afterEach(()=>{clearSession();vi.unstubAllGlobals();});
it('sends an operation key while preserving the authenticated CSRF and JSON headers',async()=>{
  const fetcher=vi.fn().mockResolvedValueOnce(new Response(JSON.stringify({csrf_token:'fixture-csrf'})))
    .mockResolvedValueOnce(new Response(JSON.stringify({id:'fixture-result'})));
  vi.stubGlobal('fetch',fetcher);
  await session('fixture-bootstrap');
  await request('/discovery/manual/links','POST',{url:'https://example.com/video'},false,{'Idempotency-Key':'fixture-operation'});
  const init=fetcher.mock.calls[1][1] as RequestInit;
  expect(init.headers).toMatchObject({'Idempotency-Key':'fixture-operation','X-CSRF-Token':'fixture-csrf','Content-Type':'application/json'});
  expect(init.credentials).toBe('include');
  expect(init.cache).toBe('no-store');
});
