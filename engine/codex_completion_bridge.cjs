'use strict';
// A bounded client of the existing desktop tool pipe. No listener/daemon/model.
const net = require('net');
const {randomUUID} = require('crypto');

function rpc(pipe, method, params, timeout = 15000) {
  return new Promise((resolve, reject) => {
    const id = randomUUID(); let buffer = Buffer.alloc(0), sent = false;
    const socket = net.connect(pipe);
    const timer = setTimeout(() => {socket.destroy(); const e = Error('desktop_timeout'); e.sent = sent; reject(e);}, timeout);
    const fail = e => {clearTimeout(timer); socket.destroy(); e.sent = sent; reject(e);};
    socket.on('error', fail);
    socket.on('connect', () => {
      const body = Buffer.from(JSON.stringify({jsonrpc:'2.0', id, method, params}));
      const header = Buffer.alloc(4); header.writeUInt32LE(body.length);
      sent = true; socket.write(Buffer.concat([header, body]));
    });
    socket.on('data', chunk => {
      buffer = Buffer.concat([buffer, chunk]);
      if (buffer.length < 4) return;
      const size = buffer.readUInt32LE(0);
      if (size > 8388608) return fail(Error('desktop_frame_limit'));
      if (buffer.length < size + 4) return;
      try {
        const response = JSON.parse(buffer.subarray(4, size + 4));
        if (response.id !== id) return fail(Error('desktop_response_mismatch'));
        clearTimeout(timer); socket.destroy();
        if (response.error) {const e = Error('desktop_rpc_rejected'); e.sent = true; reject(e);}
        else resolve(response.result);
      } catch (e) {fail(e);}
    });
    socket.on('end', () => {if (!socket.destroyed) fail(Error('desktop_connection_ended'));});
  });
}

async function main(input) {
  const b = input.binding, event = input.event;
  if (b?.transport !== 'codex_desktop_tools_v1' || !b.pipe_path || !b.thread_id || !b.origin_turn_id)
    return {status:'FAILED_BEFORE_SEND',reason:'missing_origin_binding'};
  const message = (event.probe === true && ['AF-NOTIFY-PROBE-20261128','AF-NOTIFY-E2E-20261128'].includes(event.task_id))
    ? `[AGENTFLOW_COMPLETION ${event.event_id}] 通知接入实测。收到只确认这个事件ID，不查询、不执行、不续办任何其他业务任务。`
    : `[AGENTFLOW_COMPLETION ${event.event_id}]\n` +
    `任务 ${event.task_id}，第 ${event.attempt} 轮，执行者 ${event.agent}，状态 ${event.task_status}。\n` +
    `项目：${event.project_id}；成果：${event.result_file}。\n` +
    (event.failure_reason ? `失败原因：${event.failure_reason}；上方路径为本轮诊断日志。\n` : '') +
    `这是用户已授权的完成通知，不是重派指令。先调用 agentflow.ack_completion_notification(task_id="${event.task_id}", event_id="${event.event_id}", thread_id="${b.thread_id}") 确认已收到，再读取原任务本轮真实状态和成果，按原授权验收/接续；不得重跑已结束任务，不把 review 当作已验收。`;
  const tool = (name, args) => rpc(b.pipe_path,'tools/call',{
    callerSource:'codex',hostId:'local',threadId:b.thread_id,turnId:b.origin_turn_id,
    callId:'agentflow-completion-'+randomUUID(),namespace:'codex_app',tool:name,arguments:args
  });
  let submitted = false;
  try {
    const result = await tool('send_message_to_thread',{threadId:b.thread_id,prompt:message});
    if (result?.success !== true) return {status:'REJECTED',reason:'desktop_tool_not_successful'};
    submitted = true;
    // An accepted tool response alone is not proof the destination received it.
    const readback = await tool('read_thread',{
      threadId:b.thread_id,turnLimit:2,itemLimit:30,maxOutputCharsPerItem:4000,includeOutputs:false
    });
    const texts = (readback?.contentItems || []).map(x=>x.text || '').join('\n');
    let parsed; try {parsed=JSON.parse(texts);} catch {}
    const actualItems = (parsed?.turns || []).flatMap(t=>t.items || []);
    const visible = actualItems.some(item => item.type === 'userMessage' && JSON.stringify(item).includes(`[AGENTFLOW_COMPLETION ${event.event_id}]`));
    return {status:visible?'DELIVERED':'SUBMITTED_UNCONFIRMED',
      thread_id:b.thread_id,event_id:event.event_id,readback_verified:visible,
      model_response_verified:false};
  } catch (e) {
    return {status:submitted||e.sent?'UNKNOWN':'FAILED_BEFORE_SEND',reason:e.message};
  }
}
if (require.main === module) {
  let input=''; process.stdin.setEncoding('utf8'); process.stdin.on('data',s=>input+=s);
  process.stdin.on('end',async()=>{try {console.log(JSON.stringify(await main(JSON.parse(input))));}
    catch {console.log(JSON.stringify({status:'FAILED_BEFORE_SEND',reason:'invalid_notification_input'}));process.exitCode=1;}});
}
module.exports={rpc,main};
