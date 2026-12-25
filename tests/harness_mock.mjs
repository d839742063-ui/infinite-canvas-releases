import fs from 'node:fs'
const out=new URL('./report.jsonl',import.meta.url)
globalThis.fetch=async (url,options={})=>{
  const body=JSON.parse(options.body || '{}')
  fs.appendFileSync(out,JSON.stringify({url:String(url),model:body.model,tools:body.tools?.map(t=>t.name),messages:body.messages,skill:JSON.stringify(body).includes('SKILL_TEXT'),hasName:JSON.stringify(body).includes('canvas-1')})+'\n')
  if(!body.messages)return Response.json({data:[]})
  const use = body.messages.length<3 && !JSON.stringify(body.messages).includes("tool_result")
  const events=[
    {type:"message_start",message:{type:"message",id:"msg_test",role:"assistant",content:[],model:body.model,usage:{input_tokens:5,output_tokens:0}}},
    {type:"content_block_start",index:0,content_block:{...(use ? {type:"tool_use",name:"skill",id:"tool_call_1",input:{}} : {type:"text",text:""})}},
    {type:"content_block_delta",index:0,delta:{...(use ? {type:"input_json_delta",partial_json:JSON.stringify({name:"canvas-1"})} : {type:"text_delta",text:"ok-test"})}},
    {type:"content_block_stop",index:0},
    {type:"message_delta",delta:{stop_reason:use?"tool_use":"end_turn",stop_sequence:null},usage:{output_tokens:5}},
    {type:"message_stop"}
  ]
  return new Response(events.map(e=>'event: '+e.type+'\ndata: '+JSON.stringify(e)+'\n\n').join(''),{headers:{'content-type':'text/event-stream'}})
}