/** Smoke test the production frontend with a local simulated microphone and owner-only API.
 * Run against a prepared, isolated Next build: CARE_BASE_URL=http://127.0.0.1:... node tools/check-voice-continuity.mjs
 */
import assert from 'node:assert/strict';
import {chromium} from 'playwright-core';
import {readFileSync} from 'node:fs';
import {runInNewContext} from 'node:vm';

// Exercise the deployed worklet itself. Every unpaused frame reaches ASR,
// even when the meter and the activity clock reject it.
function checkCapture(){
  let Capture;
  const frames=[];
  runInNewContext(readFileSync(new URL('../public/audio/pcm-capture.js',import.meta.url),'utf8'),{
    sampleRate:16000,
    AudioWorkletProcessor:class {port={postMessage:frame=>frames.push(frame)};},
    registerProcessor:(_,processor)=>{Capture=processor;},
  });
  const capture=new Capture({processorOptions:{vadRms:1480}});
  const tone=(hz,peak)=>Float32Array.from({length:320},(_,i)=>peak*Math.sin(2*Math.PI*hz*i/16000));
  const send=frame=>{capture.process([[frame]]);return frames.at(-1);};
  for(const input of [tone(50,.3),tone(6000,.4),tone(200,.03)]){
    for(let i=0;i<15;i++)assert.equal(send(input).level,0);
  }
  const voice=tone(200,.17);
  assert.equal(send(voice).speech,false);
  for(let i=0;i<12;i++)send(new Float32Array(320));
  for(let i=0;i<5;i++)assert.equal(send(voice).speech,false);
  assert.equal(send(voice).speech,true);
  assert.equal(frames.length,64);
  assert(frames.every(frame=>frame.pcm.byteLength===640));
  capture.port.onmessage();
  assert.equal(send(voice).speech,false);
  console.log('PASS worklet threshold, debounce, reset and continuous PCM');
}
checkCapture();

const base = new URL(process.env.CARE_BASE_URL);
assert(['localhost','127.0.0.1'].includes(base.hostname));
const browser = await chromium.launch({
  executablePath: process.env.BROWSER_EXE || 'C:/Program Files/Google/Chrome/Application/chrome.exe',
  headless: true,
  args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream', '--no-proxy-server'],
});

try {
  async function checkProgress(page,percentages){
    const dialog=page.getByRole('dialog');
    for(const pct of percentages){
      await dialog.getByText(pct+'%',{exact:true}).waitFor({timeout:10000});
      assert.equal(await dialog.getByRole('progressbar').getAttribute('value'),String(pct));
      assert.equal(await dialog.locator('button, .voice-logout-link').count(),0,
        'No early exit during normal progress at '+pct+'%');
    }
  }
  for (const scenario of ['progress','logout-poll-error','logout-partial','no-task']) {
    const context = await browser.newContext({viewport: {width: 390, height: 844}, locale: 'zh-CN'});
    const page = await context.newPage();
    const errors = [];
    let saved = false, finalizes = 0, polls = 0, connects=0, frames=0, saves=0, live;
    page.setDefaultTimeout(13000);
    const history = [{message_id:'prior', role:'user', text:'刚才聊到散步', final:true, sequence_no:1}];
    page.on('pageerror', error => errors.push(error.message));
    await page.addInitScript(() => {
      if (location.pathname === '/robot-care/voice') localStorage.setItem('access_token', 'synthetic-only');
      // Deterministic room silence rather than Chrome's periodic fake-device tone.
      navigator.mediaDevices.getUserMedia=async()=>{
        const source=new AudioContext(), destination=source.createMediaStreamDestination();
        const silent=source.createConstantSource();
        silent.offset.value=0;
        silent.connect(destination);
        silent.start();
        return destination.stream;
      };
    });
    await page.route('**/api/**', async route => {
      const path = new URL(route.request().url()).pathname;
      let json = {};
      if (path === '/api/auth/me') json = {username:'fixture', can_manage_reports:false, emergency_contact_complete:true};
      else if (path === '/api/deployment') json = {role:'edge'};
      else if (path === '/api/robot-voice/config') json = {enabled:true, voices:[{id:'voice',name:'示例音色'}], silence_seconds:20};
      else if (path === '/api/robot-voice/session/active') json = {recording_session_id:12, messages:history, saving:false};
      else if (path === '/api/robot-voice/session/finalize') {
        finalizes++;
        assert.equal(route.request().method(), 'POST');
        json = {finalized:true,recording_session_id:12,sega_queued:scenario!=='no-task',
                sega_status:scenario==='no-task'?'skipped_below_threshold':'pending'};
      } else if (path === '/api/robot-voice/sega/sessions/12') {
        if(!finalizes)return route.fulfill({json:{automatic_status:null}});
        if(scenario==='logout-poll-error')return route.abort('connectionreset');
        if(scenario==='logout-partial')return route.fulfill({json:{
          phase:'report_partial',progress_pct:99,phase_message:'部分发言分析未完成',
        }});
        const steps = [[45,'正在提取语音与文本特征'],[80,'正在进行 SEGA 模型推理'],[100,'分析完成']];
        const [progress_pct,phase_message] = steps[Math.min(polls++,2)];
        json = {progress_pct,phase_message};
      } else if (path.includes('/sessions')) json = {items:[],next_cursor:null};
      return route.fulfill({json});
    });
    await page.routeWebSocket('**/api/robot-voice/live', socket => {
      live=socket;
      connects++;
      const emit=data=>socket.send(JSON.stringify(data));
      function checkpoint(reason){
        saves++;
        emit({type:'status',state:reason,in_place:true,message:'正在自动保存对话记录…'});
        setTimeout(()=>emit({type:'save.progress',percent:20,message:'整理本段语音'}),100);
        setTimeout(()=>emit({type:'save.progress',percent:65,message:'同步对话记录'}),420);
        setTimeout(()=>{
          emit({type:'save.progress',percent:100,message:'自动保存完成'});
          emit({type:'records.saved',recording_session_id:12,in_place:true,dirty:false});
        },1100);
      }
      socket.onMessage(message => {
        if (typeof message !== 'string'){frames++;return;}
        const command = JSON.parse(message);
        if (command.type === 'authenticate') emit({type:'session.ready',resumed:true,recording_session_id:12});
        if (command.type === 'unmute' && !saved&&scenario==='progress') {
          saved = true;
          history.push({message_id:'current',role:'user',text:'想继续聊聊',final:true,sequence_no:2});
          emit({type:'transcript.final',...history[1]});
          setTimeout(()=>checkpoint('silence_timeout'),800);
        }
        if(command.type==='checkpoint')checkpoint('checkpoint');
        if(command.type==='finish'){
          emit({type:'records.saved',recording_session_id:12});
          socket.close();
        }
      });
    });
    await page.goto(new URL('/robot-care/voice',base).href);
    const start = page.getByRole('button',{name:'开始对话',exact:true});
    await page.getByText('刚才聊到散步',{exact:true}).waitFor();
    assert.equal(await page.locator('.voice-controls button').count(),3);
    assert.equal(await page.getByText('结束并保存',{exact:true}).count(),0);
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth+1));
    if (scenario==='progress') {
      assert(await start.isDisabled());
      await page.getByText('想继续聊聊',{exact:true}).waitFor();
      await page.getByText(/静默自动保存倒计时/).waitFor();
      const progress=page.getByRole('progressbar',{name:'自动保存进度'});
      const atProgress=value=>page.waitForFunction(v=>document.querySelector('.voice-checkpoint progress')?.value===v,value,{polling:20,timeout:5000});
      await atProgress(20);
      const stopped=frames;
      await atProgress(65);
      assert(await start.isDisabled());
      assert.equal(frames,stopped);
      await page.getByText('已自动保存，请继续说话。',{exact:true}).waitFor();
      assert.equal(await progress.getAttribute('value'),'100');
      await page.waitForTimeout(1350);
      assert(frames>stopped&&connects===1&&saves===1);
      assert(await start.isDisabled());
      await page.getByText(/倒计时 · 20 秒/).waitFor();
      const setHidden=value=>page.evaluate(hidden=>{
        Object.defineProperty(document,'hidden',{configurable:true,value:hidden});
        document.dispatchEvent(new Event('visibilitychange'));
      },value);
      const button=name=>page.getByRole('button',{name,exact:true});
      await button('暂停对话').click();
      await setHidden(true);
      await setHidden(false);
      assert(await button('继续对话').isVisible()&&await start.isDisabled());
      assert.equal(saves,1);
      await button('继续对话').click();
      await setHidden(true);
      await page.getByText(/自动保存完成 · 100%/).waitFor();
      const hiddenFrames=frames;
      await page.waitForTimeout(350);
      assert.equal(frames,hiddenFrames);
      await setHidden(false);
      await page.waitForTimeout(350);
      assert(frames>hiddenFrames&&saves===2&&connects===1);
      await setHidden(true);
      await atProgress(65);
      await page.getByText(/自动保存完成 · 100%/).waitFor();
      live.send(JSON.stringify({type:'status',state:'time_limit',message:'已到单次连接时限'}));
      live.close();
      await page.waitForTimeout(200);
      await setHidden(false);
      await page.getByText('正在倾听',{exact:true}).waitFor();
      for(let i=0;i<40&&connects<2;i++)await page.waitForTimeout(100);
      assert.equal(connects,2);
      assert.equal(finalizes,0);
      await page.reload();
      await page.getByText('想继续聊聊',{exact:true}).waitFor();
      await page.getByText('正在倾听',{exact:true}).waitFor();
      assert.equal(finalizes,0,'Reload must not seal an open session');
      assert(await start.isDisabled());
      await page.getByRole('link',{name:'报告摘要',exact:true}).click();
      await page.getByText('对话已自动保存 100%',{exact:true}).waitFor();
      await page.getByRole('link',{name:'语音陪伴',exact:true}).click();
      await page.getByText('正在倾听',{exact:true}).waitFor();
      await page.getByText('想继续聊聊',{exact:true}).waitFor();
      assert(await start.isDisabled());
      assert.equal(connects,4);
      assert.equal(finalizes,0);
      live.send(JSON.stringify({type:'transcript.final',role:'user',text:'接着聊',message_id:'u3'}));
      await page.waitForFunction(()=>document.body.innerText.includes('倒计时 · 11 秒'),null,{polling:40});
      await button('暂停对话').click();
      await page.waitForTimeout(1200);
      await page.getByText(/倒计时 · 11 秒（已暂停）/).waitFor();
      await button('继续对话').click();
      await page.getByText(/倒计时 · 10 秒$/).waitFor({timeout:1700});
    }
    await page.getByRole('button',{name:'退出登录',exact:true}).click();
    if (scenario==='progress') {
      await checkProgress(page,[15,45,80,100]);
    } else if(scenario!=='no-task'){
      await checkProgress(page,[15]);
      const dialog=page.getByRole('dialog');
      if(scenario==='logout-partial')await dialog.getByText('99%',{exact:true}).waitFor();
      else await dialog.getByRole('alert').waitFor();
      assert.equal(await dialog.locator('button').count(),1);
      await dialog.getByRole('button',{name:'直接退出登录',exact:true}).click();
    }
    await page.waitForURL('**/login');
    assert.equal(finalizes,1);
    assert.equal(await page.evaluate(()=>localStorage.getItem('access_token')),null);
    assert.deepEqual(errors,[]);
    console.log('PASS',scenario);
    await context.close();
  }
  for (const mode of ['report','reconnect','report-partial','report-poll-error']) {
    const context=await browser.newContext({viewport:{width:390,height:844},locale:'zh-CN'});
    const page=await context.newPage();
    page.setDefaultTimeout(10000);
    let finalized=false, connections=0, frames=0, sid=null, live, polls=0;
    const errors=[], commands=[], reports=[];
    page.on('pageerror',err=>errors.push(err.message));
    await page.addInitScript(()=>{
      localStorage.setItem('access_token','synthetic-only');
      sessionStorage.setItem('care-report-scope',JSON.stringify({period:'three_days'}));
    });
    await page.route('**/api/**',route=>{
      const url=new URL(route.request().url()), path=url.pathname;
      let json={};
      if(path.endsWith('/auth/me'))json={username:'fixture',can_manage_reports:false,emergency_contact_complete:true};
      else if(path.endsWith('/config'))json={enabled:true,voices:[],silence_seconds:20};
      else if(path.endsWith('/session/active'))json={
        recording_session_id:sid,saving:false,messages:sid?[{message_id:'u1',role:'user',text:'今天很开心',final:true}]:[],
      };
      else if(path.endsWith('/session/finalize')){
        assert.equal(route.request().method(),'POST');
        assert.equal(finalized,false);
        assert.equal(sid,12);
        finalized=true;
        sid=null;
        json={finalized:true,recording_session_id:12,sega_queued:mode!=='report',sega_status:mode==='report'?'skipped_below_threshold':'pending'};
      }else if(path.endsWith('/sega/sessions/12')){
        if(!finalized)return route.fulfill({json:{automatic_status:null}});
        assert.equal(url.searchParams.get('include_report'),'true');
        if(mode==='report-poll-error')return route.abort('connectionreset');
        if(mode==='report-partial')return route.fulfill({json:{
          phase:'report_partial',progress_pct:99,phase_message:'部分发言分析未完成',
        }});
        const pct=[45,80,92,100][Math.min(3,polls++)];
        json={phase:pct===92?'report_sentiment':'analyzing',progress_pct:pct,phase_message:'报告进度 '+pct};
      }else if(path.endsWith('/robot-records/sessions')){
        json={items:[13,12].map(id=>({recording_session_id:id,external_session_id:'voice_'+id,
          state:'closed',is_complete:true,started_at:'2026-12-'+id+'T01:00:00Z',ended_at:'2026-12-'+id+'T01:10:00Z'})),next_cursor:null};
      }else if(path.includes('/reports/template')){
        reports.push(path+url.search);
        const field={title:'示例',text:'合成摘要'};
        json={username:'fixture',combined_score:{confidence:0,score:null},instruments:[],signals:[],
          suggestions:['测试建议'],emotion_trend:{points:[{key:'1',label:'1',score:100,count:1}]},
          summary_sections:{emotion_life:field,sleep_interest:field,daily_function:field}};
      }
      return route.fulfill({json});
    });
    await page.routeWebSocket('**/api/robot-voice/live',ws=>{
      connections++;
      live=ws;
      let greeted=false;
      ws.onMessage(data=>{
        if(typeof data!=='string'){frames++;return;}
        const {type}=JSON.parse(data);
        commands.push(type);
        if(type==='authenticate')ws.send(JSON.stringify({type:'session.ready'}));
        if(type==='unmute'&&!greeted){
          greeted=true;
          sid=finalized?14:12;
          ws.send(JSON.stringify({type:'transcript.final',role:'user',message_id:'u1',text:finalized?'新对话':'今天很开心'}));
          ws.send(JSON.stringify({type:'audio.delta',audio:Buffer.alloc(240000).toString('base64'),message_id:'a1',rate:24000}));
        }
        if(type==='mute'){
          ws.send(JSON.stringify({type:'playback.clear'}));
          ws.send(JSON.stringify({type:'status',state:'interrupted',message:'迟到的打断回执'}));
          ws.send(JSON.stringify({type:'audio.delta',audio:'AAAAAA==',message_id:'late'}));
        }
        if(type==='finish'){
          ws.send(JSON.stringify({type:'records.saved',recording_session_id:12}));
          ws.close();
        }
      });
    });
    await page.goto(new URL('/robot-care/voice',base).href);
    const button=name=>page.getByRole('button',{name,exact:true});
    const start=button('开始对话'), pause=button('暂停对话'), end=button('结束对话并查看报告');
    await start.waitFor();
    assert(await end.isDisabled()&&await pause.isDisabled());
    await start.click();
    await page.getByText('助手正在回复',{exact:true}).waitFor();
    await page.waitForTimeout(300);
    assert(frames>0);
    await pause.click();
    await page.getByText('对话已暂停',{exact:true}).waitFor();
    await page.waitForTimeout(200);
    assert.deepEqual(commands.slice(-2),['interrupt','mute']);
    const previous=frames;
    await page.waitForTimeout(650);
    assert.equal(frames,previous);
    assert(await start.isDisabled());
    assert.equal(await page.getByText(/倒计时.*已暂停/).count(),1);
    assert.equal(await page.getByRole('progressbar').count(),0);
    assert(!finalized&&!commands.includes('finish'));
    if(mode==='reconnect'){
      live.close();
      await page.waitForTimeout(200);
      assert(await page.getByText('对话已暂停',{exact:true}).isVisible());
    }
    if(mode==='report'||mode==='reconnect'){
      await button('继续对话').click();
      await pause.waitFor();
      await page.waitForTimeout(350);
      assert(frames>previous);
      assert.equal(connections,mode==='report'?1:2);
    }
    await end.click();
    await page.getByText('正在结束对话并生成报告',{exact:true}).waitFor();
    if(mode==='report-partial'||mode==='report-poll-error'){
      await checkProgress(page,[15]);
      const dialog=page.getByRole('dialog');
      if(mode==='report-partial')await dialog.getByText('99%',{exact:true}).waitFor();
      else await dialog.getByRole('alert').waitFor();
      assert.equal(await dialog.locator('button').count(),1);
      await button('查看当前报告').click();
    }else await checkProgress(page,[15,45,80,92,100]);
    await page.waitForURL('**/robot-care/report?period=session&session=12');
    await page.getByText('测试建议',{exact:true}).waitFor();
    assert.deepEqual(reports,['/api/robot-insights/reports/template/12?period=session']);
    assert.equal(await page.getByTestId('emotion-point').count(),1);
    assert.equal(await page.getByLabel('选择对话').inputValue(),'12');
    assert.equal(await page.evaluate(()=>localStorage.getItem('access_token')),'synthetic-only');
    assert.equal(await page.evaluate(()=>sessionStorage.getItem('care-report-scope')),null);
    assert.equal(commands.filter(c=>c==='finish').length,1);
    await page.getByRole('link',{name:'语音陪伴',exact:true}).click();
    await start.waitFor();
    assert(await end.isDisabled());
    await start.click();
    await page.getByText('新对话',{exact:true}).waitFor();
    assert.equal(sid,14);
    assert.deepEqual(errors,[]);
    await context.close();
    console.log('PASS',mode);
  }
  for(const scenario of ['gate-live','gate-reconnect','gate-navigation']){
    const page=await browser.newPage({viewport:{width:390,height:844},locale:'zh-CN'});
    page.setDefaultTimeout(10000);
    const errors=[],auth=[];
    let live,frames=0,polls=0;
    page.on('pageerror',e=>errors.push(e.message));
    await page.addInitScript(()=>localStorage.setItem('access_token','synthetic-only'));
    await page.route('**/api/**',route=>{
      const path=new URL(route.request().url()).pathname;
      let json={};
      if(path.endsWith('/auth/me'))json={username:'fixture',can_manage_reports:false,emergency_contact_complete:true};
      else if(path.endsWith('/config'))json={enabled:true,voices:[],silence_seconds:20};
      else if(path.endsWith('/session/active'))json={recording_session_id:27,saving:false,
        messages:[{role:'user',message_id:'u9',text:'我想接着聊聊',final:true}]};
      else if(path.endsWith('/sega/sessions/27')){
        const steps=[['awaiting_sentiment',15],['pending',15],['running',45],['running',80],['succeeded',100]];
        const [automatic_status,progress_pct]=scenario==='gate-navigation'?steps[Math.min(4,polls++)]:steps[4];
        json={automatic_status,progress_pct,phase_message:'模拟分析进度'};
      }else if(path.endsWith('/session/finalize'))errors.push('unexpected finalize');
      return route.fulfill({json});
    });
    await page.routeWebSocket('**/api/robot-voice/live',ws=>{
      live=ws;
      ws.onMessage(data=>{
        if(typeof data!=='string'){frames++;return;}
        const message=JSON.parse(data);
        if(message.type==='authenticate'){
          auth.push(message.type);
          ws.send(JSON.stringify({type:'session.ready',recording_session_id:27,resumed:true}));
        }
      });
    });
    await page.goto(new URL('/robot-care/voice',base).href);
    const checkLocked=async n=>{
      await page.waitForFunction(p=>document.querySelector('.voice-checkpoint progress')?.value===p,n,{polling:20});
      assert.equal(await page.locator('.voice-controls button:disabled').count(),3);
    };
    if(scenario==='gate-navigation'){
      for(const n of [15,45,80,100]){
        await checkLocked(n);
        assert.equal(auth.length,0);
      }
    }else{
      await page.getByText('正在倾听',{exact:true}).waitFor();
      await page.waitForTimeout(250);
      assert(frames>0);
      live.send(JSON.stringify({type:'status',in_place:true,state:'silence_timeout',message:'保存中'}));
      for(const n of [20,65,15,45,80,100]){
        live.send(JSON.stringify({type:'save.progress',percent:n,message:'正在进行模拟分析'}));
        await checkLocked(n);
        const frozen=frames;
        await page.waitForTimeout(150);
        assert.equal(frames,frozen);
      }
      const reconnect=scenario==='gate-reconnect';
      live.send(JSON.stringify({type:'records.saved',recording_session_id:27,in_place:true,reconnect,dirty:false}));
      if(reconnect){
        live.close();
        for(let i=0;i<60&&auth.length<2;i++)await page.waitForTimeout(100);
      }
    }
    await page.getByText('正在倾听',{exact:true}).waitFor();
    const before=frames;
    await page.waitForTimeout(400);
    assert(frames>before);
    assert.equal(auth.length,scenario==='gate-reconnect'?2:1);
    assert(await page.getByRole('button',{name:'开始对话',exact:true}).isDisabled());
    assert(await page.getByRole('button',{name:'暂停对话',exact:true}).isEnabled());
    assert(await page.getByRole('button',{name:'结束对话并查看报告',exact:true}).isEnabled());
    // Next also mounts its route announcer with role=alert.
    assert.deepEqual(await page.locator('.voice-console [role=alert], .care-error').allTextContents(),[]);
    assert.deepEqual(errors,[]);
    await page.close();
    console.log('PASS',scenario);
  }
  // The first POST committed on the server, but the proxy dropped its response.
  for(const mode of ['known-id','latest','logout','stale']){
    const page=await browser.newPage({locale:'zh-CN'});
    page.setDefaultTimeout(10000);
    let attempts=0, lookups=0, polls=0;
    const reports=[];
    const archive=(id,age=0)=>({recording_session_id:id,external_session_id:'voice_'+id,
      state:'closed',is_complete:true,is_test:false,started_at:new Date(Date.now()-age-60000).toISOString(),
      ended_at:new Date(Date.now()-age).toISOString()});
    await page.addInitScript(()=>{
      if(location.pathname==='/robot-care/voice')localStorage.setItem('access_token','synthetic-only');
    });
    await page.route('**/api/**',route=>{
      const url=new URL(route.request().url()),path=url.pathname;
      let json={};
      if(path.endsWith('/auth/me'))json={username:'fixture',can_manage_reports:false,emergency_contact_complete:true};
      else if(path.endsWith('/config'))json={enabled:true,voices:[],silence_seconds:20,is_test:false};
      else if(path.endsWith('/session/active'))json={recording_session_id:null,saving:false,messages:[]};
      else if(path.endsWith('/session/finalize')){
        assert.equal(route.request().method(),'POST');
        if(++attempts===1)return route.abort('connectionreset');
        json={recording_session_id:null,finalized:false,sega_queued:false,sega_status:'not_queued'};
      }else if(path.endsWith('/robot-records/sessions/12')){
        assert.equal(mode,'known-id');
        lookups++;
        json=archive(12);
      }else if(path.endsWith('/robot-records/sessions')){
        if(url.searchParams.get('limit')==='20')lookups++;
        json={items:[{...archive(15),is_test:true},{...archive(14),is_complete:false},
          {...archive(13),state:'open'},archive(11,3600000),archive(12,mode==='stale'?3600000:0)],next_cursor:null};
      }else if(path.endsWith('/sega/sessions/12')){
        polls++;
        json={phase:'succeeded',progress_pct:100,phase_message:'分析完成'};
      }else if(path.includes('/reports/template')){
        reports.push(path);
        const field={title:'示例',text:'摘要'};
        json={username:'fixture',combined_score:{confidence:0,score:null},instruments:[],signals:[],
          suggestions:['重试成功'],emotion_trend:{points:[]},
          summary_sections:{emotion_life:field,sleep_interest:field,daily_function:field}};
      }
      return route.fulfill({json});
    });
    await page.routeWebSocket('**/api/robot-voice/live',ws=>{
      ws.onMessage(data=>{
        if(typeof data!=='string')return;
        const {type}=JSON.parse(data);
        if(type==='authenticate')ws.send(JSON.stringify({type:'session.ready',recording_session_id:mode==='known-id'?12:null}));
        if(type==='unmute')ws.send(JSON.stringify({type:'transcript.final',role:'user',message_id:'last',text:'最后一句'}));
        if(type==='finish')ws.close();
      });
    });
    await page.goto(new URL('/robot-care/voice',base).href);
    const button=name=>page.getByRole('button',{name,exact:true});
    await button('开始对话').click();
    await page.getByText('最后一句',{exact:true}).waitFor();
    await button(mode==='logout'?'退出登录':'结束对话并查看报告').click();
    await button('重试保存').waitFor();
    const fallback=mode==='logout'?'直接退出，下次登录时重试结段':'返回语音陪伴';
    assert(await button(fallback).isVisible());
    assert.equal(await page.getByRole('dialog').locator('button').count(),2);
    await button('重试保存').click();
    if(mode==='logout'){
      await page.waitForURL('**/login');
      assert.equal(await page.evaluate(()=>localStorage.getItem('access_token')),null);
      assert.equal(lookups,0);
    }else if(mode==='stale'){
      await page.getByText(/暂未查到本轮完整记录/).waitFor();
      assert.equal(reports.length,0);
      assert.equal(polls,0);
    }else{
      await page.getByText('重试成功',{exact:true}).waitFor();
      assert.equal(new URL(page.url()).searchParams.get('session'),'12');
      assert.equal(await page.evaluate(()=>localStorage.getItem('access_token')),'synthetic-only');
      assert.equal(lookups,1);
      assert.equal(polls,1);
      assert.deepEqual(reports,['/api/robot-insights/reports/template/12']);
    }
    assert.equal(attempts,2);
    await page.close();
    console.log('PASS lost finalize response:',mode);
  }
} finally {
  await browser.close();
}
