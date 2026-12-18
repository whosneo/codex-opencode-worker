import test from 'node:test';
import assert from 'node:assert/strict';
import {run} from './sdk.mjs';

const model = {providerID:'opencode-go',id:'deepseek-v4.1-flash'};
const key = model.providerID + '/' + model.id;

async function simulate(args, selected=model) {
  const output = [];
  let sent = false;
  const session = {
    create: async () => ({id:'ses_test'}),
    get: async () => ({model:selected,location:{directory:'/other'}}),
    prompt: async () => {sent=true; return {time:{created:1}};}
  };
  const message = {list: async () => ({data:sent ? [
    {type:'assistant', id:'a', time:{created:2}, finish:'stop',content:[
      {type:'reasoning',text:'private'}, {type:'text',text:'OK'}]},
    {type:'idle', id:'b', time:{created:3}, outcome:'succeeded'}
  ]:[]})};
  const code = await run(args, {
    discover:async () => ({url:'http://localhost'}),
    make:()=>({session,message}),write:x=>output.push(x),timeoutMs:500,pollMs:5,
  });
  return {code,sent,output};
}

test('SDK emits only visible assistant text', async () => {
  const {code,output}=await simulate([key,'','hello']);
  assert.equal(code,0);
  assert.equal(output.find(e=>e.type==='text').part.text,'OK');
  assert.doesNotMatch(JSON.stringify(output),/private/);
});
test('no prompt on unsupported model, mismatched provider or foreign session', async () => {
  for (const r of [await simulate(['direct/model','','hello']),
    await simulate([key,'','hello'], {...model,providerID:'direct'}),
    await simulate([key,'ses_elsewhere','hello'])]) {
    assert.notEqual(r.code,0);
    assert.equal(r.sent,false);
  }
});
