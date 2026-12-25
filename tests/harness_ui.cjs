// Run through harness_desktop.py with an intercepted model. No live credentials.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
(async()=>{
  const base=process.argv[2];
  const browser=await chromium.launch({channel:"msedge",headless:true});
  const errors=[],requests=[];
  try {
    const page=await browser.newPage({viewport:{width:1366,height:800}});
    page.setDefaultTimeout(9000);
    page.on("pageerror",e=>{errors.push(e.message);console.error(e.message)});
    await page.route("**/*",async r=>{
      const req=r.request(), path=req.url().slice(base.length);
      if(!req.url().startsWith(base+"/") || /^\/(comfy\/|_canvas\/update)/.test(path))return r.abort();
      if(path==="/_canvas/harness/chat" || path==="/deepseek/chat"){
        requests.push(req.postDataJSON());
        if(path==="/deepseek/chat")return r.fulfill({status:200,contentType:"text/event-stream",body:'data: {"choices":[{"delta":{"content":"image-ok"}}]}\n\ndata: [DONE]\n\n'});
      }
      return r.continue();
    });
    await page.goto(base+"/index.html");
    await page.click("#coverEnter");
    const create=async name=>{
      page.once("dialog",dialog=>dialog.accept(name));
      await page.click("#btnNewProject");
      await page.click("#btnDeepSeek");
    };
    await create("技能测试");
    await page.fill("#deepseekKey","sk-local-test");
    await page.click("#deepseekKeyForm button");
    await page.click("#hOpen");
    await page.waitForSelector("#hRuntime:has-text('dsh')");
    for(const name of ['ksrmj','seedance-clip-writer']){
      const card=page.locator('#hSkills .hCard').filter({hasText:name});
      assert.equal(await card.count(),1);
      assert(await card.locator('input').isChecked());
      assert((await card.locator('details p').textContent()).length>4000);
      await card.locator('input').uncheck();
    }
    await page.setInputFiles("#hFiles" ,{name:"SKILL.md",mimeType:"text/markdown",
      buffer:Buffer.from("---\nname: 场景延续\ndescription: 检查镜头衔接\n---\nSKILL_TEXT")});
    await page.waitForSelector("#hSkills label:has-text('场景延续')");
    await page.fill("#hMemory","主角穿深灰色风衣");
    if(process.env.HARNESS_SCREENSHOT)await page.locator("#deepseekPanel").screenshot({path:process.env.HARNESS_SCREENSHOT});
    await page.click("#hSave");
    await page.fill("#deepseekInput","记住：默认画幅 16:9");
    await page.click("#deepseekSend");
    assert.equal(requests.length,0);
    await page.fill("#deepseekInput","使用场景延续技能检查镜头");
    await page.click("#deepseekSend");
    await page.waitForSelector("#deepseekSend:enabled:visible",{timeout:30000});
    assert.match(await page.textContent("#deepseekMessages"),/ok-test/,await page.textContent("#deepseekStatus"));
    assert.match(await page.textContent("#deepseekMessages"),/已加载 场景延续 · 已附项目记忆/);
    assert.equal(requests[0].skills.length,1);
    assert.match(requests[0].memory,/16:9/);
    await page.click("#deepseekNewChat");
    await page.click("#hOpen");
    assert.match(await page.inputValue("#hMemory"),/16:9/);
    await page.click("#hClose");
    await page.setInputFiles("#deepseekFiles",{name:"sample.png",mimeType:"image/png",
      buffer:Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/lMsAAAAASUVORK5CYII=","base64")});
    await page.waitForSelector("#deepseekDraftImages img");
    await page.fill("#deepseekInput","看图");
    await page.click("#deepseekSend");
    await page.waitForSelector("#deepseekMessages .assistant:has-text('image-ok')");
    assert.match(JSON.stringify(requests[1].messages),/SKILL_TEXT/);
    assert.match(JSON.stringify(requests[1].messages),/16:9/);
    await page.reload();
    await page.click("#coverEnter");
    await page.locator(".project-card").filter({hasText:"技能测试"}).first().click();
    await page.click("#btnDeepSeek");
    await page.click("#hOpen");
    assert.match(await page.inputValue("#hMemory"),/16:9/);
    assert.equal(await page.locator("#hSkills :checked").count(),1);
    await page.click("#hClear");
    await page.click("#hSave");
    await page.click("#hOpen");
    assert.equal(await page.inputValue("#hMemory"),"");
    await page.keyboard.press("Escape");
    await page.click("#btnBackProjects");
    await create("隔离检查");
    await page.click("#hOpen");
    assert.equal(await page.locator("#hSkills :checked").count(),2);
    assert.equal(await page.locator("#hSkills .hCard").count(),4);
    assert.equal(await page.inputValue("#hMemory"),"");
    await page.locator('#hSkills .hCard').filter({hasText:'ksrmj'}).getByText('移除').click();
    await page.click('#hSave');
    await page.click('#hOpen');
    assert.equal(await page.locator('#hSkills .hCard').count(),3);
    await page.click('#hClose');
    await page.evaluate(()=>{
      const key=Object.keys(localStorage).find(k=>k.includes('canvas-harness-v1:') && JSON.parse(localStorage[k]).skills.length===3);
      const old=JSON.parse(localStorage[key]);
      delete old.promptSkillsV1;
      old.skills.find(s=>s.name==='seedance-clip-writer').body='CUSTOM_BODY';
      localStorage[key]=JSON.stringify(old);
    });
    await page.reload();
    await page.click('#coverEnter');
    await page.locator('.project-card').filter({hasText:'隔离检查'}).first().click();
    await page.click('#btnDeepSeek');
    await page.click('#hOpen');
    assert.equal(await page.locator('#hSkills .hCard').count(),4);
    assert.equal(await page.locator('#hSkills :checked').count(),1);
    assert.equal(await page.locator('#hSkills .hCard').filter({hasText:'CUSTOM_BODY'}).count(),1);
    assert.deepEqual(errors,[]);
    console.log("PASS skills, memory, image context, reload, project isolation");
  } finally {await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
