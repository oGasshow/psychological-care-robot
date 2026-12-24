const http=require('http'),fs=require('fs'),crypto=require('crypto')
const {chromium}=require('/opt/robot-care-central/app/frontend/node_modules/playwright-core')
const origin='http://127.0.0.1:3011',docs=new Map()
let busy=0
async function pdf({uid,test,period,sid},token){
 const browser=await chromium.launch()
 try{
 const page=await browser.newPage({serviceWorkers:'block'})
 page.setDefaultTimeout(17000)
 await page.route('**/*',r=>new URL(r.request().url()).origin===origin?r.continue():r.abort())
 await page.addInitScript(({origin,token})=>{if(location.origin===origin)localStorage.setItem('access_token',token)},{origin,token})
 await page.goto(origin+'/care-admin/users/'+uid+'?test='+Number(test)+(period==='session'?'&session='+sid:''),{waitUntil:'domcontentloaded'})
 const article=page.locator('article.template-report')
 const periodBox=page.locator('#management-report-period')
 await periodBox.waitFor()
 if(period==='session'){
 await article.waitFor()
 if(await page.locator('#management-session').inputValue()!==sid)throw Error('session mismatch')
 }else{
 const ready=page.waitForResponse(r=>r.url().includes('/users/'+uid+'/template-report?period='+period+'&')&&r.ok())
 await Promise.all([ready,periodBox.selectOption(period)])
 await article.waitFor()
 }
 if(await periodBox.inputValue()!==period)throw Error('period mismatch')
 await page.emulateMedia({media:'print'})
 await page.addStyleTag({path:__dirname+'/print.css'})
 await page.evaluate(()=>document.fonts.ready)
 return await page.pdf({format:'A4',printBackground:true,preferCSSPageSize:true})
 }finally{await browser.close()}
}
http.createServer(async(req,res)=>{
 const send=(code,data='',mime='text/plain')=>{res.writeHead(code,{'Content-Type':mime,'Cache-Control':'no-store'});res.end(data)}
 try{
 const path=req.url
 if(req.method==='GET'&&['/__wx/sdk.js','/__wx/bridge.js'].includes(path))return send(200,fs.readFileSync(path.slice(6)),'application/javascript; charset=utf-8')
 if(req.method==='GET'&&/^\/__wx\/pdf\/[a-f0-9]{64}$/.test(path)){
 const key=path.split('/').pop(),file=docs.get(key);docs.delete(key)
 if(!file)return send(404)
 res.setHeader('Content-Disposition','attachment; filename="report.pdf"')
 return send(200,file,'application/pdf')
 }
 if(req.method!=='POST'||path!=='/__wx/export')return send(404)
 const authorization=req.headers.authorization
 if(!authorization?.startsWith('Bearer '))return send(401)
 const me=await fetch(origin+'/api/auth/me',{headers:{authorization},redirect:'error',signal:AbortSignal.timeout(6000)})
 if(!me.ok||!(await me.json()).can_manage_reports)return send(403)
 let raw='';for await(const chunk of req){raw+=chunk;if(raw.length>2048)return send(413)}
 const b=JSON.parse(raw),id=x=>typeof x==='string'&&/^[1-9][0-9]{0,14}$/.test(x)
 if(!id(b.uid)||typeof b.test!=='boolean'||!['session','three_days','week'].includes(b.period)||(b.period==='session'&&!id(b.sid)))return send(400)
 if(busy>=2||docs.size>=12)return send(429)
 busy++
 try{
 const data=await pdf(b,authorization.slice(7))
 const ticket=crypto.randomBytes(32).toString('hex')
 docs.set(ticket,data);setTimeout(()=>docs.delete(ticket),90000).unref()
 send(200,JSON.stringify({ticket}),'application/json')
 }finally{busy--}
 }catch(e){console.error(e.name);send(502)}
}).listen(51925,'127.0.0.1')
