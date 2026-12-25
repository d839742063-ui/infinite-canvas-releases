const {chromium}=require('playwright');
const fs=require('fs'),assert=require('node:assert/strict'),path=require('path');
const {execFileSync}=require('child_process');
(async()=>{
 const root=process.argv[2]||path.resolve(__dirname,'..');
 const browser=await chromium.launch({channel:'msedge',headless:true});
 try{
 const page=await browser.newPage();
 page.setDefaultTimeout(3500);
 page.on("pageerror",e=>console.error(e.message));
 const html=fs.readFileSync(path.join(root,'index.html'),'utf8')
   .replace('  async function runNodeGeneration(node) {','window.testNode=async pp=>{const n=state.nodes.at(-1);n.presetId="minimax-h3-wenwu";n.text="test";n.presetParamsById[n.presetId]=pp;await runNodeGeneration(n);return window.lastGraph}; async function runNodeGeneration(node) {')
   .replace('if (trackedVideo) preparedProgress = await prepareComfyVideoSocket(clientId);','if(trackedVideo){window.lastGraph=workflow;return;}');
 await page.route('**/*',r=>r.request().url().endsWith('index.html')?r.fulfill({contentType:'text/html;charset=utf-8',body:html}):r.request().url().includes('/comfy/system_stats')?r.fulfill({json:{}}):r.abort());
 await page.goto('http://127.0.0.1:8123/index.html');
 await page.click('#coverEnter');
 page.once('dialog',d=>d.accept('pool'));
 await page.click('#btnNewProject');
 await page.mouse.click(520,350,{button:'right'});
 await page.click('.context-item[data-create="video"]');
 for(const combatSpeed of ['on','off']){
   const pp={combatSpeed,steps:11,transitionStep:5,clipName:'provider_h3.safetensors',duration:7,seed:190,chunks:6,speedValue:2,previewFps:15};
   const desktop=await page.evaluate(pp=>window.testNode(pp),pp);
   assert(desktop);
   const script='import sys,json;sys.path.insert(0,sys.argv[1]);from mobile.pool_comfy import workflow;print(json.dumps(workflow(dict(model="h3",prompt="test",seed=190),defaults=dict(params={"minimax-h3-wenwu":json.load(sys.stdin)}))))';
   const bot=JSON.parse(execFileSync(process.env.PYTHON||'python',['-B','-c',script,root],{input:JSON.stringify(pp)}));
   delete desktop['999'];
   delete desktop['364'].inputs.videopreview;
   Object.assign(desktop['364'].inputs,{filename_prefix:'CanvasPool',save_metadata:false});
   for(const id of new Set([...Object.keys(desktop),...Object.keys(bot)]))assert.deepEqual(bot[id],desktop[id],'node '+id);
   console.log('PASS H3 desktop vs pool',combatSpeed,Object.keys(bot).length);
 }
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
