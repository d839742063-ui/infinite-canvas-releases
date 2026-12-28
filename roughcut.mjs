import {Input, BlobSource, ALL_FORMATS, CanvasSink, AudioBufferSink, Output, BufferTarget,
  Mp4OutputFormat, WebMOutputFormat, CanvasSource, AudioBufferSource, canEncodeVideo, canEncodeAudio} from "./vendor/mediabunny.min.mjs";

const fps=30, rate=48000;
// Reuse the encoded Dogking shots and the original complete soundtrack.
import {EncodedPacketSink,EncodedVideoPacketSource,EncodedAudioPacketSource} from "./vendor/mediabunny.min.mjs";
export async function joinSwap(master,parts){
  const opened=[];
  function open(blob){
    const input=new Input({source:new BlobSource(blob),formats:ALL_FORMATS});
    opened.push(input);
    return input;
  }
  try{
    const full=open(master),original=await full.getPrimaryVideoTrack(),audio=await full.getPrimaryAudioTrack();
    const inputs=await Promise.all(parts.map(async ({blob,original:before},i)=>{
      const video=await open(blob).getPrimaryVideoTrack();
      if(!video||await video.getCodec()!=="avc")throw Error("第 "+(i+1)+" 段需要 H.264 视频");
      const cfg=await video.getDecoderConfig(),length=await video.computeDuration();
      let span=length;
      if(before&&before!==blob){
        const old=await open(before).getPrimaryVideoTrack();
        span=await old.computeDuration();
        if(Math.abs(length-span)>.09)throw Error("第 "+(i+1)+" 段时长不匹配，请按原切点重跑");
      }
      return {video,cfg,length,span};
    }));
    const signature=c=>[c.codedWidth,c.codedHeight,c.codec,...new Uint8Array(c.description)].join(",");
    if(!inputs.length||inputs.some(x=>signature(x.cfg)!==signature(inputs[0].cfg)))
      throw Error("分段编码或尺寸不一致，请沿用原分辨率和帧率重跑");
    if(Math.abs(inputs.reduce((s,x)=>s+x.span,0)-await original.computeDuration())>.05)
      throw Error("分段总时长与成片不一致，请核对原任务");
    const output=new Output({format:new Mp4OutputFormat(),target:new BufferTarget()});
    const v=new EncodedVideoPacketSource("avc");
    output.addVideoTrack(v);
    const a=audio?new EncodedAudioPacketSource(await audio.getCodec()):null;
    if(a)output.addAudioTrack(a);
    await output.start();
    let offset=0;
    for(const {video,cfg,length,span} of inputs){
      const origin=await video.getFirstTimestamp(),scale=span/length;
      let first=true;
      for await(const packet of new EncodedPacketSink(video).packets()){
        if(first&&packet.type!=="key")throw Error("分段缺失首个关键帧");
        await v.add(packet.clone({timestamp:offset+(packet.timestamp-origin)*scale,duration:packet.duration*scale}),first?{decoderConfig:cfg}:undefined);
        first=false;
      }
      offset+=span;
    }
    v.close();
    if(a){
      const cfg=await audio.getDecoderConfig();
      for await(const packet of new EncodedPacketSink(audio).packets()){
        if(packet.timestamp>=0)await a.add(packet,{decoderConfig:cfg});
      }
      a.close();
    }
    await output.finalize();
    return new Blob([output.target.buffer],{type:"video/mp4"});
  }finally{for(const input of opened)input.dispose()}
}
async function audioPart(track,start,length,signal) {
  const context=new OfflineAudioContext(2,length,rate);
  if(track){
    const end=start+length/rate;
    for await(const {buffer,timestamp} of new AudioBufferSink(track).buffers(start,end)){
      signal.throwIfAborted();
      const offset=Math.max(0,start-timestamp);
      if(offset>=buffer.duration)continue;
      const node=context.createBufferSource();
      node.buffer=buffer;
      node.connect(context.destination);
      node.start(Math.max(0,timestamp-start),offset);
    }
  }
  return context.startRendering();
}

async function encode(clips,signal,progress) {
  const first=clips[0];
  const scale=Math.min(1,1920/Math.max(first.w,first.h),1080/Math.min(first.w,first.h));
  const width=Math.max(2,Math.round(first.w*scale/2)*2),height=Math.max(2,Math.round(first.h*scale/2)*2);
  const canvas=document.createElement('canvas');
  canvas.width=width; canvas.height=height;
  const ctx=canvas.getContext('2d',{alpha:false});
  const videoConfig={width,height,bitrate:6500000};
  const audioConfig={numberOfChannels:2,sampleRate:rate,bitrate:160000};
  const sound=clips.some(c=>c.audio&&!c.muted);
  const mp4=await canEncodeVideo('avc',videoConfig)&&(!sound||await canEncodeAudio('aac',audioConfig));
  if(!mp4&&(!await canEncodeVideo('vp9',videoConfig)||(sound&&!await canEncodeAudio('opus',audioConfig))))
    throw Error("当前系统无法编码此视频，请更新 WebView2 或尝试静音导出。");
  const output=new Output({format:mp4?new Mp4OutputFormat():new WebMOutputFormat(),target:new BufferTarget()});
  const video=new CanvasSource(canvas,{codec:mp4?'avc':'vp9',bitrate:videoConfig.bitrate,keyFrameInterval:2});
  const audio=sound?new AudioBufferSource({codec:mp4?'aac':'opus',bitrate:audioConfig.bitrate}):null;
  output.addVideoTrack(video,{frameRate:fps});
  if(audio)output.addAudioTrack(audio);
  let frame=0;
  const frames=c=>Math.max(1,Math.round((c.end-c.start)*fps));
  const total=clips.reduce((n,c)=>n+frames(c),0);
  await output.start();
  try{
    for(const clip of clips){
      const count=frames(clip);
      const start=clip.start+clip.origin;
      const times=Array.from({length:count},(_,i)=>start+i/fps);
      let last=null;
      const sink=new CanvasSink(clip.video,{width,height,fit:"contain",poolSize:3});
      let index=0;
      for await(const sample of sink.canvasesAtTimestamps(times)){
        signal.throwIfAborted();
        if(sample)last=sample.canvas;
        ctx.fillStyle="#000";ctx.fillRect(0,0,width,height);
        if(last)ctx.drawImage(last,0,0);
        await video.add(frame/fps,1/fps,{keyFrame:index===0});
        frame++;index++;
        if(frame%5===0)progress(frame/total);
        // Bound audio working memory for long clips.
        if(audio&&(index%150===0||index===count)){
          const n=index%150||150;
          await audio.add(await audioPart(clip.muted?null:clip.audio,start+(index-n)/fps,n*rate/fps,signal));
        }
      }
      if(!last)throw Error("无法解码片段 "+clip.name);
    }
    signal.throwIfAborted();
    await output.finalize();
    return new Blob([output.target.buffer],{type:mp4?'video/mp4':'video/webm'});
  }catch(err){await output.cancel().catch(()=>{});throw err}
}

export async function edit(dialog,sources,save,others=[]){
  const $=id=>dialog.querySelector('#cut'+id);
  const player=$('Player'),status=$('Status'),strip=$('Strip'),seek=$('Seek');
  const assets=[],clips=[];
  let tickId,current=0,playing=false,busy=false,closed=false,drag=-1,controller;
  const duration=c=>c.end-c.start;
  const clock=t=>{const cs=Math.round(t*100);return Math.floor(cs/6000)+':'+((cs%6000)/100).toFixed(2).padStart(5,'0')};
  const controls=dialog.querySelector('fieldset');
  controls.disabled=true;
  $('Export').disabled=true;
  status.textContent="正在读取素材…";
  dialog.oncancel=e=>{if(busy){e.preventDefault();controller.abort()}};
  dialog.onclose=()=>{
    closed=true;playing=false;player.pause();player.removeAttribute('src');player.load();
    for(const a of assets){a.input.dispose();URL.revokeObjectURL(a.url)}
    track.replaceChildren();$('Zoom').value=0;$('Add').replaceChildren();
    dialog.replaceWith(dialog.cloneNode(true));
  };
  $('Close').onclick=()=>busy?controller.abort():dialog.close();
  dialog.showModal();
  const stop=()=>{cancelAnimationFrame(tickId);playing=false;player.pause();$('Play').textContent="▶ 连续预览"};
  function update(){
    if(closed||trimming||!clips.length)return;
    const c=clips[current];
    const time=Math.min(c.end,Math.max(c.start,player.currentTime));
    seek.value=time;position(time);
    $('Time').textContent=clock(time)+' / '+clock(c.length);
    $('Split').disabled=time-c.start<0.1||c.end-time<0.1;
    if(playing&&player.currentTime>=c.end-0.01)next();
  }
  function next(){
    if(!playing)return;
    if(current===clips.length-1){stop();return}
    select(current+1,true);
  }
  function play(){
    playing=true;$('Play').textContent="Ⅱ 暂停";
    player.play().catch(err=>{if(err.name!=="AbortError"){stop();status.textContent="当前片段无法播放"}});
  }
  const track=$('Track'),head=document.createElement('div'),cache=new WeakMap();
  head.id='cutHead';
  let queue=Promise.resolve(),trimming=false;
  function film(c,width){
    const n=Math.min(48,Math.ceil(width/88)),key=[n,c.start,c.end].join('/');
    if(cache.get(c)?.key===key)return cache.get(c).canvas;
    const canvas=document.createElement('canvas');
    canvas.width=n*96;canvas.height=64;
    cache.set(c,{key,canvas});
    const times=Array.from({length:n},(_,j)=>c.origin+c.start+duration(c)*(j+.5)/n);
    queue=queue.then(async()=>{
      if(closed||!canvas.isConnected)return;
      const sink=new CanvasSink(c.video,{width:96,height:64,fit:'contain',poolSize:2});
      const ctx=canvas.getContext('2d');
      let j=0;
      for await(const frame of sink.canvasesAtTimestamps(times)){
        if(closed||!canvas.isConnected)return;
        if(frame)ctx.drawImage(frame.canvas,j*96,0,96,64);
        j++;
      }
      canvas.dataset.ready='1';
    }).catch(()=>{canvas.title='缩略图读取失败'});
    return canvas;
  }
  const sum=i=>clips.slice(0,i).reduce((t,c)=>t+duration(c),0);
  function position(time){
    const el=track.children[current],c=clips[current],dt=time-c.start;
    const x=el.offsetLeft+el.offsetWidth*dt/duration(c);
    head.style.left=x+'px';$('Elapsed').textContent=clock(sum(current)+dt);
    if(playing&&(x<strip.scrollLeft||x>strip.scrollLeft+strip.clientWidth-3))strip.scrollLeft=x-20;
  }
  function grip(el,c,k,left){
    const g=document.createElement('div');
    g.className='cutGrip '+(left?'left':'right');g.title=left?'拖动调整入点':'拖动调整出点';
    el.append(g);
    g.onpointerdown=e=>{
      if(busy||trimming||e.button!==0||c.length<.1)return;
      e.preventDefault();g.setPointerCapture(e.pointerId);g.classList.add('active');
      select(k,false,true);trimming=true;
      const start=c.start,end=c.end,scale=el.getBoundingClientRect().width/(end-start);
      const canvas=el.querySelector('canvas');
      canvas.style.width=canvas.offsetWidth+'px';
      g.onpointermove=m=>{
        if(m.pointerId!==e.pointerId)return;
        const delta=(m.clientX-e.clientX)/scale;
        if(left)c.start=Math.max(0,Math.min(end-.1,start+delta));
        else c.end=Math.min(c.length,Math.max(start+.1,end+delta));
        const shift=(c.start-start)*scale;
        el.style.marginLeft=shift+'px';canvas.style.marginLeft=-shift+'px';
        el.style.width=duration(c)*scale+'px';
        const t=left?c.start:c.end;
        player.currentTime=left?t:t-.001;seek.min=c.start;seek.max=c.end;seek.value=t;
        $('In').value=c.start.toFixed(3);$('Out').value=c.end.toFixed(3);
        $('Time').textContent=clock(t)+' / '+clock(c.length);
        $('Total').textContent=clips.length+' 段 · '+clock(sum(clips.length));
        status.textContent=(left?'入点 ':'出点 ')+clock(t)+' · 保留 '+clock(duration(c));
        position(t);
      };
      g.onpointerup=g.onpointercancel=g.onlostpointercapture=m=>{
        if(m.pointerId!==e.pointerId||!trimming)return;
        if(m.type!=='pointerup'){c.start=start;c.end=end}
        trimming=false;canvas.style.cssText='';select(k);
        if(!left){player.currentTime=c.end-.001;update()}
      };
    };
  }
  function render(){
    const total=sum(clips.length),scale=Math.min(50000/total,Math.max(1,(strip.clientWidth-20)/total)*2**Number($('Zoom').value));
    track.replaceChildren();
    clips.forEach((part,k)=>{
      const el=document.createElement('div'),ticks=document.createElement('div');
      const width=Math.max(64,duration(part)*scale);
      el.className='cutPart';el.style.width=width+'px';
      ticks.className='cutTicks';
      const step=Math.max(.1,Math.ceil(850*duration(part)/width)/10);
      for(let t=0;t<duration(part);t+=step){
        const label=document.createElement('span');
        label.style.left=100*t/duration(part)+'%';label.textContent=clock(sum(k)+t);ticks.append(label);
      }
      ticks.onpointerdown=e=>{
        if(busy||trimming)return;
        ticks.setPointerCapture(e.pointerId);select(k,false,true);
        ticks.onpointermove=m=>{
          if(!ticks.hasPointerCapture(m.pointerId))return;
          const r=ticks.getBoundingClientRect();
          player.currentTime=part.start+duration(part)*Math.max(0,Math.min(1,(m.clientX-r.left)/r.width));update();
        };
        ticks.onpointermove(e);
      };
      const b=document.createElement('button');
      b.type='button';b.draggable=true;b.setAttribute('aria-pressed',String(k===current));
      const label=document.createElement('span');label.className='cutCaption';
      label.textContent=(k+1)+' · '+duration(part).toFixed(2)+'s '+(part.muted?'静音 ':'')+part.name;b.title=part.name;
      b.append(label,film(part,width));
      b.onclick=()=>select(k);
      b.ondragstart=e=>{drag=k;e.dataTransfer.setData('text/plain',String(k))};
      b.ondragover=e=>e.preventDefault();
      b.ondrop=e=>{e.preventDefault();e.stopPropagation();if(drag>=0)move(drag,k);drag=-1};
      b.ondragend=()=>{drag=-1};
      el.append(ticks,b);grip(el,part,k,true);grip(el,part,k,false);track.append(el);
    });
    track.append(head);
    $('Total').textContent=clips.length+' 段 · '+clock(total);
  }
  $('Zoom').oninput=()=>{render();update();strip.scrollLeft=head.offsetLeft-strip.clientWidth/2};
  function select(i,auto=false,keep=false){
    stop();current=i;
    const c=clips[i];
    if(player.src!==c.url)player.src=c.url;
    player.muted=c.muted;
    player.currentTime=c.start;
    seek.min=c.start;seek.max=c.end;seek.value=c.start;
    $('In').value=c.start.toFixed(3);$('Out').value=c.end.toFixed(3);
    $('Mute').checked=c.muted;
    $('Left').disabled=i===0;$('Right').disabled=i===clips.length-1;
    $('Delete').disabled=clips.length===1;
    if(keep)track.querySelectorAll('button').forEach((b,k)=>b.setAttribute('aria-pressed',String(k===i)));
    else {render();track.children[i].scrollIntoView({block:'nearest',inline:'nearest'})}
    status.textContent='拖两端裁剪 · 拖中间排序 · 拖刻度预览';
    update();if(auto)play();
  }
  function move(from,to){clips.splice(to,0,clips.splice(from,1)[0]);select(to)}
  function trim(start,end){
    const c=clips[current];
    if(!Number.isFinite(start+end)||start<0||end>c.length+.001||end-start<.1){
      $('In').value=c.start.toFixed(3);$('Out').value=c.end.toFixed(3);
      status.textContent='请在原片时长内保留至少 0.1 秒';return;
    }
    c.start=start;c.end=Math.min(end,c.length);select(current);
  }
  $('Play').onclick=()=>{
    if(playing)return stop();
    if(player.currentTime>=clips[current].end-.02)select(current===clips.length-1?0:current);
    play();
  };
  player.onended=next;
  player.onseeked=player.onloadedmetadata=update;
  player.onplay=()=>{cancelAnimationFrame(tickId);function tick(){if(!playing||closed)return;update();if(playing)tickId=requestAnimationFrame(tick)}tickId=requestAnimationFrame(tick)};
  seek.oninput=()=>{stop();player.currentTime=+seek.value;update()};
  $('MarkIn').onclick=()=>trim(+seek.value,clips[current].end);
  $('MarkOut').onclick=()=>trim(clips[current].start,+seek.value);
  $('In').onchange=$('Out').onchange=()=>trim($('In').valueAsNumber,$('Out').valueAsNumber);
  $('Reset').onclick=()=>trim(0,clips[current].length);
  $('Split').onclick=()=>{
    const c=clips[current],time=+seek.value;
    if(time-c.start<.1||c.end-time<.1)return;
    clips.splice(current+1,0,{...c,start:time});c.end=time;select(current+1);
  };
  $('Mute').onchange=()=>{clips[current].muted=$('Mute').checked;player.muted=$('Mute').checked;const t=+seek.value;select(current);player.currentTime=t};
  $('Left').onclick=()=>move(current,current-1);
  $('Right').onclick=()=>move(current,current+1);
  $('Delete').onclick=()=>{clips.splice(current,1);select(Math.min(current,clips.length-1))};
  const catalog=sources.concat(others);
  $('Add').onchange=async()=>{
    if(!$('Add').value)return;
    stop();
    const source=catalog[Number($('Add').value)];
    $('Add').value="";
    controls.disabled=$('Export').disabled=true;
    status.textContent="正在读取素材…";
    const a=source.asset||await load(source);
    if(closed)return;
    controls.disabled=$('Export').disabled=false;
    if(a){clips.push({...a});select(clips.length-1)}
  };
  $('Export').onclick=async()=>{
    if(busy)return;
    stop();busy=controls.disabled=$('Export').disabled=true;
    controller=new AbortController();
    $('Close').textContent="取消导出";
    status.textContent="正在合成 0%";
    try{
      const blob=await encode(clips,controller.signal,x=>status.textContent="正在合成 "+Math.floor(x*100)+"%");
      controller.signal.throwIfAborted();
      status.textContent="正在保存…";$('Close').disabled=true;
      await save(blob);dialog.close();
    }catch(error){status.textContent=controller.signal.aborted?'已取消导出':'合成失败 · '+error.message}
    finally{busy=controls.disabled=$('Export').disabled=$('Close').disabled=false;$('Close').textContent="关闭"}
  };
  $('Add').add(new Option("＋ 追加素材",""));
  catalog.forEach((s,i)=>$('Add').add(new Option(s.name,String(i))));
  async function load(source){
    let input;
    try{
      const blob=await source.load();
      if(closed)return;
      input=new Input({source:new BlobSource(blob),formats:ALL_FORMATS});
      const video=await input.getPrimaryVideoTrack();
      if(!video||!await video.canDecode())throw Error('不支持的视频编码');
      const origin=await video.getFirstTimestamp();
      const length=(await video.computeDuration())-origin;
      const audio=await input.getPrimaryAudioTrack();
      if(!Number.isFinite(length)||length<.1)throw Error("无效时长");
      if(closed){input.dispose();return}
      const w=await video.getDisplayWidth(),h=await video.getDisplayHeight();
      if(closed){input.dispose();return}
      const asset={name:source.name,input,url:URL.createObjectURL(blob),video,audio,origin,length,start:0,end:length,
        muted:false,w,h};
      assets.push(asset);source.asset=asset;return asset;
    }catch(err){input?.dispose();status.textContent=source.name+" 加载失败 · "+err.message;return}
  }
  for(const source of sources){const a=await load(source);if(!a)return;clips.push({...a})}
  controls.disabled=$('Export').disabled=false;
  select(0);
}
