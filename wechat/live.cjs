'use strict'
process.env.NODE_ENV='production'
const http=require('http'), fs=require('fs'),crypto=require('crypto')
const dep=require('module').createRequire(require('path').resolve(__dirname,'../frontend/package.json'))
const {chromium}=dep('playwright-core'),render=require('./live-render.cjs')
const upstream='http://127.0.0.1:53111/api/', base='http://127.0.0.1:51922'
const sessions=new Map(),previews=new Map()
const key=()=>crypto.randomBytes(24).toString('hex')
function fail(status,message){throw Object.assign(new Error(message),{status})}
function end(id){sessions.delete(id);for(const [k,v] of previews)if(v.id===id)previews.delete(k)}
setInterval(()=>{for(const [id,v] of sessions)if(v.until<Date.now())end(id)
 for(const [k,v] of previews)if(v.until<Date.now())previews.delete(k)},30000).unref()
async function call(path,token,login,update){
 const r=await fetch(upstream+path,{method:login||update?'POST':'GET',redirect:'error',signal:AbortSignal.timeout(60000),
 headers:login?{'Content-Type':'application/json'}:{'Content-Type':'application/json',Authorization:'Bearer '+token},body:login||update?JSON.stringify(login||update):undefined})
 if(!r.ok)fail(r.status,login?'登录失败，请核对账号和密码':r.status===401?'登录已过期，请重新登录':r.status===403?'当前账号无报告管理权限':r.status===404?'报告不存在或已移除':'服务器暂时无法提供报告，请重试')
 return r.json()
}
async function json(req){
 let s='';req.setEncoding('utf8')
 for await(const c of req){s+=c;if(s.length>8192)fail(413,'请求过长')}
 try{const b=JSON.parse(s);if(b&&typeof b==='object')return b}catch{}
 fail(400,'请求格式错误')
}
const assets={'/care.css':['text/css',fs.readFileSync(__dirname+'/../frontend/src/app/robot-care/care.css')],'/psych-test-qr.svg':['image/svg+xml',fs.readFileSync(__dirname+'/../frontend/public/psych-test-qr.svg')]}
async function sharedPdf(doc,token){
 const base='http://127.0.0.1:53223/__wx/'
 const signal=AbortSignal.timeout(40000)
 const r=await fetch(base+'export',{method:'POST',headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},body:JSON.stringify(doc.input),signal,redirect:'error'})
 if(!r.ok)throw Error('export '+r.status)
 const {ticket}=await r.json()
 if(!/^[a-f0-9]{64}$/.test(ticket))throw Error('invalid ticket')
 const f=await fetch(base+'pdf/'+ticket,{signal,redirect:'error'})
 const data=Buffer.from(await f.arrayBuffer())
 if(!f.ok||data.subarray(0,5).toString()!=='%PDF-')throw Error('invalid PDF')
 console.log('shared PDF',data.length)
 return data
}
async function pdf(html){
 const browser=await chromium.launch({channel:'msedge',headless:true})
 try{
 const p=await browser.newPage()
 await p.route('**/*',route=>{
 const u=new URL(route.request().url()),a=assets[u.pathname]
 if(u.origin!==base||!a)return route.abort()
 return route.fulfill({body:a[1],contentType:a[0]})})
 await p.setContent(html.replace('<head>','<head>').replace('<meta charset','<base href="'+base+'/"><meta charset'),{waitUntil:'load'})
 await p.evaluate(()=>document.fonts.ready)
 if(!await p.locator('.pdf-panel').count())fail(500,'报告未就绪')
 return await p.pdf({format:'A4',printBackground:true,preferCSSPageSize:true})
 }finally{await browser.close()}
}
function auth(id){const a=sessions.get(id);if(!a||a.until<Date.now())fail(401,'请重新登录');return a}
function number(v){if(!Number.isSafeInteger(v)||v<=0)fail(400,'请选择学生和会话');return v}
async function route(req,res){
 const u=new URL(req.url,base),path=u.pathname,method=req.method
 res.setHeader('Cache-Control','private, no-store');res.setHeader('Referrer-Policy','no-referrer');res.setHeader('X-Content-Type-Options','nosniff')
 function send(data,type='application/json; charset=utf-8'){res.setHeader('Content-Type',type);res.end(Buffer.isBuffer(data)||typeof data==='string'?data:JSON.stringify(data))}
 if(method==='GET'&&Object.hasOwn(assets,path))return send(assets[path][1],assets[path][0])
 if(path==='/health')return send({status:'ok'})
 if(path.startsWith('/view/')&&method==='GET'){
 const ticket=path.slice(6),v=previews.get(ticket)
 if(!v||v.until<Date.now())fail(410,'预览已过期，请返回重新打开')
 const doc=auth(v.id).docs.get(v.doc)
 if(!doc)fail(410,'请重新选择报告')
 return send(doc.html,'text/html; charset=utf-8')
 }
 if(method==='POST'&&path==='/login'){
 const {username,password}=await json(req)
 if(!username||!password)fail(400,'请输入管理员账号和密码')
 const {access_token}=await call('auth/login',null,{username,password})
 const me=await call('auth/me',access_token)
 if(me.can_manage_reports!==true)fail(403,'请使用报告管理员账号')
 const id=key();sessions.set(id,{token:access_token,until:Date.now()+1800000,docs:new Map()})
 return send({session:id})
 }
 const id=(req.headers.authorization||'').replace(/^Bearer /,''),a=auth(id)
 if(method==='POST'&&path==='/logout'){end(id);return send({ok:true})}
 if(method==='GET'&&path.startsWith('/pdf/')){
 const doc=a.docs.get(path.slice(5));if(!doc)fail(410,'请重新选择报告')
 await call('auth/me',a.token).then(m=>{if(!m.can_manage_reports)fail(403,'无访问权限')})
 doc.file??=sharedPdf(doc,a.token).catch(e=>{if(e.cause?.code==='ECONNREFUSED')return pdf(doc.html);throw e}).catch(e=>{doc.file=null;throw e})
 const data=await doc.file;auth(id)
 res.setHeader('Content-Disposition','attachment; filename="'+doc.name+'.pdf"')
 return send(data,'application/pdf')
 }
 if(method!=='POST')fail(404,'无此接口')
 const b=await json(req),get=p=>call('care-management/'+p,a.token)
 const query=new URLSearchParams({is_test:String(b.test===true),limit:'20'})
 if(b.cursor)query.set('cursor',b.cursor)
 if(path==='/students'){query.set('q',String(b.q||'').trim());return send(await get('users?'+query))}
 if(path==='/alerts'){
  const data=await get('safety-alerts?is_test='+String(b.test===true)+'&limit=30')
  return send({pending_count:data.pending_count,items:data.items.map(({user_id,username,session_id,occurred_at,is_complete,source_hash,contact_name,contact_phone})=>({user_id,username,session_id,occurred_at,is_complete,source_hash,contact_name,contact_phone}))})
 }
 if(path==='/ack'){
  if(!b.source_hash||typeof b.source_hash!=='string')fail(400,'请刷新提醒')
  await call('care-management/safety-alerts/'+number(b.sid)+'/acknowledge',a.token,null,{source_hash:b.source_hash})
  return send({ok:true})
 }
 if(path==='/sessions'){
  const prefix='users/'+number(b.uid),test=String(b.test===true)
  const person=await get(prefix+'?is_test='+test)
  const items=[]
  let cursor=null
  do{
   const page=await get(prefix+'/sessions?is_test='+test+'&limit=100'+(cursor?'&cursor='+encodeURIComponent(cursor):''))
   for(const r of page.items)if(r.state==='closed'&&r.is_complete)items.push({recording_session_id:r.recording_session_id,started_at:r.started_at,ended_at:r.ended_at,is_complete:true})
   cursor=page.next_cursor
  }while(cursor)
  items.sort((x,y)=>x.started_at.localeCompare(y.started_at)||x.recording_session_id-y.recording_session_id)
  items.forEach((row,i)=>row.ordinal=i+1)
  return send({items:items.reverse(),student:person,next_cursor:null})
 }
 if(path==='/report'){
 const uid=number(b.uid),period=b.period||'session'
 if(!['session','three_days','week'].includes(period))fail(400,'报告范围无效')
 const single=period==='session'
 const sid=single?number(b.sid):period
 const {report:r,user_id}=await get(single?'template-reports/'+sid+'?period=session':'users/'+uid+'/template-report?period='+period+'&is_test='+String(b.test===true))
 if(user_id!==uid||r.is_test!==(b.test===true)||r.report_range!==period)fail(409,'报告与所选学生、分组或周期不符')
 const doc=key(),name='report-'+uid+'-'+sid
 const html=render(r)
 if(a.docs.size>=5)a.docs.delete(a.docs.keys().next().value)
 a.docs.set(doc,{name,html,input:{uid:String(uid),sid:String(sid),period,test:b.test===true}})
 return send({doc,name,period:r.report_range,range:r.range_label,count:r.conversation_count,reportId:r.report_id,score:r.combined_score.score,confidence:r.combined_score.confidence})
 }
 if(path==='/preview'){
 if(!a.docs.has(b.doc))fail(410,'请重新选择报告')
 const ticket=key();previews.set(ticket,{doc:b.doc,id,until:Date.now()+90000})
 return send({path:'/view/'+ticket})
 }
 fail(404,'无此接口')
}
http.createServer((req,res)=>route(req,res).catch(e=>{if(res.headersSent)return res.end()
 res.writeHead(e.status||502,{'Content-Type':'application/json; charset=utf-8'})
 res.end(JSON.stringify({message:e.status?e.message:'请检查服务器连接或本地 PDF 服务'}))
})).listen(51922,'127.0.0.1',()=>console.log('管理员演示服务 '+base))

