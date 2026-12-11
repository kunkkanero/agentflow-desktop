'use strict';
// Calls the already connected desktop tool service; never starts an app-server.
const {rpc}=require('./codex_completion_bridge.cjs');
const {randomUUID}=require('crypto');
const path=require('path');
function unpack(result){
  if(result?.thread)return result;
  for(const item of [...(result?.contentItems||[]),...(result?.content||[])]){
    if(typeof item.text==='string')try{const d=JSON.parse(item.text);if(d.thread)return d;}catch{}
  }
  throw new Error('desktop_read_response_unrecognized');
}
function text(item){
  if(typeof item?.text==='string')return item.text;
  if(typeof item?.output?.text==='string')return item.output.text;
  const blocks=Array.isArray(item?.content)?item.content:[];
  return blocks.map(x=>typeof x.text==='string'?x.text:'').join('\n');
}
function inspect(snapshot,marker,nonce,sourceThread,options={}){
  for(const turn of snapshot.turns||[]){
    const items=turn.items||[];
    const index=items.findIndex(i=>{
      const s=text(i);
      const allowedTool=i.name==='send_message_to_thread'||(options.allowCreationInput===true&&i.name==='create_thread');
      const nativeInput=i.type==='functionCallOutput'&&i.namespace==='codex_app'&&allowedTool
        &&s.includes('<codex_delegation>')&&(!sourceThread||s.includes('<source_thread_id>'+sourceThread+'</source_thread_id>'));
      return (i.type==='userMessage'||nativeInput)&&s.includes(marker)&&s.includes(nonce);
    });
    if(index<0)continue;
    const reply=items.slice(index+1).find(i=>i.type==='agentMessage'&&
      ['final_answer','final'].includes(i.phase)&&text(i).includes(nonce));
    return {status:reply?'REPLIED':'DELIVERED',delivery_verified:true,reply_verified:!!reply,
      delivery_kind:items[index].type==='userMessage'?'user_message':
        items[index].name==='create_thread'?'desktop_creation_input':'desktop_delegation_input',
      destination_turn_id:turn.id,destination_turn_status:turn.status,
      reply:reply?text(reply).slice(0,8000):null,reply_item_id:reply?.id||null,
      target_turn_started_at:typeof turn.startedAt==='number'?new Date(turn.startedAt*1000).toISOString():null,
      target_turn_completed_at:typeof turn.completedAt==='number'?new Date(turn.completedAt*1000).toISOString():null,
      target_turn_duration_ms:typeof turn.durationMs==='number'?turn.durationMs:null};
  }
  return {status:'SUBMITTED_UNCONFIRMED',delivery_verified:false,reply_verified:false};
}
async function main(input){
  const b=input.binding;
  if(!b?.pipe_path||!b.thread_id||!b.origin_turn_id)throw new Error('missing_actual_caller_binding');
  const tool=(name,args)=>rpc(b.pipe_path,'tools/call',{
    callerSource:'codex',hostId:'local',threadId:b.thread_id,turnId:b.origin_turn_id,
    callId:'agentflow-session-'+randomUUID(),namespace:'codex_app',tool:name,arguments:args});
  const read=async turns=>unpack(await tool('read_thread',{
    threadId:input.session_id,hostId:'local',includeTurns:turns,turnLimit:5,itemLimit:70,
    maxOutputCharsPerItem:4000,includeOutputs:true}));
  if(input.operation==='describe'){
    const d=await read(false);
    return {thread:d.thread};
  }
  if(input.operation==='poll'){
    const d=await read(true);
    if(d.thread?.id!==input.session_id)throw new Error('desktop_target_identity_mismatch');
    return {...inspect(d,input.marker,input.nonce,b.thread_id,{allowCreationInput:input.allow_creation_input===true}),thread:d.thread};
  }
  if(input.operation!=='send')throw new Error('unsupported_operation');
  let sent=false;
  try{
    const d=await read(false);
    if(d.thread?.id!==input.session_id||d.thread.kind!=='codex')throw new Error('desktop_target_identity_mismatch');
    const normalized=p=>path.win32.normalize(p||'').toLowerCase();
    if(normalized(d.thread.cwd)!==normalized(input.expected_cwd))throw new Error('desktop_target_cwd_changed');
    if(!['idle','notLoaded'].includes(d.thread.status?.type))throw new Error('desktop_target_busy');
    const result=await tool('send_message_to_thread',{threadId:input.session_id,hostId:'local',prompt:input.prompt});
    sent=true;
    if(result?.success!==true)return {status:'REJECTED',reason:'desktop_send_not_successful'};
    try{
      const current=await read(true);
      return {...inspect(current,input.marker,input.nonce,b.thread_id),send_accepted:true,thread:current.thread};
    }catch{return {status:'SUBMITTED_UNCONFIRMED',send_accepted:true,reason:'readback_pending'};}
  }catch(e){
    // A failed read before sending is safe. An uncertain send must never replay.
    return {status:sent||e.sent?'UNKNOWN':'FAILED_BEFORE_SEND',reason:e.message};
  }
}
module.exports={main,inspect,unpack};
if(require.main===module){
  let input='';process.stdin.setEncoding('utf8');process.stdin.on('data',s=>input+=s);
  process.stdin.on('end',async()=>{try{console.log(JSON.stringify(await main(JSON.parse(input))));}
    catch(e){console.log(JSON.stringify({status:'FAILED_BEFORE_SEND',reason:e.message}));process.exitCode=1;}});
}
