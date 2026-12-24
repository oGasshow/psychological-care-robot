'use strict'
const fs=require('fs'),crypto=require('crypto'),http=require('http'),path=require('path')
const nacl=require('./mini/vendor/nacl-fast.min')
const keyfile=path.join(process.env.LOCALAPPDATA,'ZhongguoPreview','device.bin')
const net=require('net')
const bindIp=process.env.DEMO_PC||''
if(!net.isIPv4(bindIp)||!(/^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/.test(bindIp)))throw Error('LAN IPv4 required')
const local='http://127.0.0.1:51922'
if(process.argv.includes('--init')){
 fs.mkdirSync(path.dirname(keyfile),{recursive:true})
 if(!fs.existsSync(keyfile))fs.writeFileSync(keyfile,crypto.randomBytes(32),{flag:'wx',mode:0o600})
}
const pair=nacl.box.keyPair.fromSecretKey(new Uint8Array(fs.readFileSync(keyfile)))
if(process.argv.includes('--init')){
 const cfg={url:'http://'+bindIp+':51924/exchange',key:Buffer.from(pair.publicKey).toString('base64')}
 fs.writeFileSync('mini/phone-config.js','module.exports='+JSON.stringify(cfg))
 process.exit(0)
}
const seen=new Map()
setInterval(()=>{for(const [k,t] of seen)if(t<Date.now())seen.delete(k)},60000).unref()
async function call(data){
 const {route,body,session}=data
 if(!['/login','/logout','/alerts','/ack','/students','/sessions','/report','/pdf','/check'].includes(route))throw Error()
 if(route==='/check')return {status:200,data:{ok:true}}
 const pdf=route==='/pdf'
 if(pdf&&!/^[0-9a-f]{48}$/.test(body.doc))throw Error()
 const reply=await fetch(local+route+(pdf?'/'+body.doc:''),{method:pdf?'GET':'POST',headers:{'Content-Type':'application/json',Authorization:'Bearer '+(session||'')},body:pdf?undefined:JSON.stringify(body),signal:AbortSignal.timeout(100000)})
 if(pdf&&reply.ok)return {status:200,data:{file:Buffer.from(await reply.arrayBuffer()).toString('base64')}}
 return {status:reply.status,data:await reply.json()}
}
async function accept(req,res){
 if(req.method!=='POST'||req.url!=='/exchange')throw Error()
 let msg=''
 for await(const chunk of req){msg+=chunk;if(msg.length>24000)throw Error()}
 const env=JSON.parse(msg)
 const [pk,nonce,cipher]=[env.pk,env.nonce,env.cipher].map(x=>new Uint8Array(Buffer.from(x,'base64')))
 if(pk.length!==32||nonce.length!==24||pk.every(n=>n===0))throw Error()
 const plain=nacl.box.open(cipher,nonce,pk,pair.secretKey)
 if(!plain)throw Error()
 const data=JSON.parse(Buffer.from(plain).toString())
 const code=Buffer.from(pk).toString('hex')
 if(!Number.isFinite(data.time)||Math.abs(Date.now()-data.time)>300000||seen.has(code))throw Error()
 seen.set(code,Date.now()+610000)
 let answer
 try{answer=await call(data)}catch{answer={status:502,data:{message:'电脑报告服务暂不可用'}}}
 const iv=crypto.randomBytes(24)
 const boxed=nacl.box(Buffer.from(JSON.stringify(answer)),iv,pk,pair.secretKey)
 res.writeHead(200,{'Content-Type':'application/json','Cache-Control':'no-store'})
 res.end(JSON.stringify({nonce:iv.toString('base64'),cipher:Buffer.from(boxed).toString('base64')}))
 console.log(new Date().toISOString(),data.route,answer.status)
}
const test=process.argv.includes('--local-test')
const host=test?'127.0.0.1':bindIp
http.createServer((req,res)=>{
 const peer=req.socket.remoteAddress?.replace(/^::ffff:/,'')
 if(!test&&peer!==process.env.DEMO_PHONE){res.writeHead(403);return res.end()}
 if(!test&&(!net.isIPv4(peer)||!(/^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/.test(peer)))){res.writeHead(403);return res.end()}
 if(req.method==='GET'&&req.url==='/health'){res.writeHead(200,{'Content-Type':'text/plain; charset=utf-8'});return res.end('手机连接正常')}
 accept(req,res).catch(()=>{res.writeHead(400);res.end()})
}).listen(51924,host,()=>console.log('Ready',host,'private LAN clients'))



