/** Run with CARE_BASE_URL pointing to a local build or the local admin tunnel.
 * All API responses are synthetic. No real account, microphone or database is used.
 */
import assert from 'node:assert/strict';
import {chromium} from 'playwright-core';

const base = new URL(process.env.CARE_BASE_URL);
assert(['127.0.0.1','localhost'].includes(base.hostname));
const browser = await chromium.launch({
  executablePath: process.env.BROWSER_EXE || 'C:/Program Files/Google/Chrome/Application/chrome.exe',
  headless:true, args:['--no-proxy-server'],
});
const archived = (id, day) => ({
  recording_session_id:id, external_session_id:'voice_'+id, is_complete:true, state:'closed',
  started_at:'2026-12-'+day+'T01:00:00Z', ended_at:'2026-12-'+day+'T01:12:00Z',
  received_record_count:4, is_test:false,
});
const draft = {...archived(13,'21'),is_complete:false,state:'open',ended_at:null};
const summary = {title:'示例',text:'合成记录'};
const report = {
  username:'fixture', combined_score:{score:null,confidence:0}, instruments:[], signals:[],
  suggestions:[], emotion_trend:{points:[]}, summary_sections:{
    emotion_life:summary, sleep_interest:summary, daily_function:summary,
  },
};

try {
  for (const admin of process.env.ADMIN_ONLY ? [true] : [false,true]) {
    const page = await browser.newPage({locale:'zh-CN'});
    page.setDefaultTimeout(9000);
    const errors = [], calls = [];
    let includeHistory = true;
    page.on('pageerror',error=>errors.push(error.message));
    await page.addInitScript(()=>localStorage.setItem('access_token','fixture-only'));
    await page.route('**/api/**',route=>{
      const url = new URL(route.request().url());
      const path = url.pathname;
      let json = {items:[],next_cursor:null};
      if (path.endsWith('/auth/me')) json = {username:'fixture',can_manage_reports:admin};
      else if (path.endsWith('/users/8')) json = {user_id:8,username:'fixture',has_open_voice:true};
      else if (path.endsWith('/sessions')) {
        const older = url.searchParams.has('cursor');
        // IDs intentionally disagree with chronological order across cursor pages.
        json = {items:[...(!admin&&!older?[draft]:[]),
          ...(includeHistory?[older?archived(10,'20'):archived(12,'19')]:[])],
          next_cursor:includeHistory&&!older?'next':null};
      } else if (path.endsWith('/summary')) json = draft;
      else if (path.includes('/template')) {
        const id = path.split('/').at(-1);
        calls.push(id);
        const data = {...report,summary:'报告样本 '+id};
        json = admin?{user_id:8,report:data}:data;
      } else if (path.endsWith('/finalize')) errors.push('unexpected finalize');
      return route.fulfill({json});
    });
    if (!admin) {
      await page.goto(new URL('/robot-care',base).href);
      await page.getByTestId('open-conversation').waitFor();
      assert.deepEqual(await page.locator('.care-session-card h2').allTextContents(),['第 2 次对话','第 1 次对话']);
      await page.getByRole('link',{name:'查看已暂存原话'}).click();
      await page.getByText(/当前对话尚未结束/).waitFor();
      assert.equal(await page.getByText('生成本会话报告').count(),0);
    }
    const path = admin?'/care-admin/users/8':'/robot-care/report';
    const select = page.getByLabel('选择对话');
    for (const [query,id] of [['','10'],['?session=12','12'],['?session=13','10']]) {
      await page.goto(new URL(path+query,base).href);
      await page.getByText('系统综述：报告样本 '+id,{exact:true}).waitFor();
      assert.equal(await select.inputValue(),id);
      assert.deepEqual(await select.locator('option').allTextContents(),[
        '第 2 次对话 · 2026-12-20 09:00 至 09:12','第 1 次对话 · 2026-12-19 09:00 至 09:12',
      ]);
      await page.getByText(/下方展示已归档的对话报告/).waitFor();
    }
    await select.selectOption('12');
    await page.getByText('系统综述：报告样本 12',{exact:true}).waitFor();
    includeHistory = false;
    await page.goto(new URL(path,base).href);
    await page.getByText(/当前对话尚未结束/).waitFor();
    assert.equal(await select.count(),0);
    assert.deepEqual(calls,['10','12','10','12']);
    assert.deepEqual(errors,[]);
    console.log('PASS',admin?'manager':'owner','archive selection and draft isolation');
    await page.close();
  }
} finally {
  await browser.close();
}
