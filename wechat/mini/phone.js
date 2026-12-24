const nacl=require('./vendor/nacl-fast.min.js')
const cfg=require('./phone-config')
const b64=a=>wx.arrayBufferToBase64(a.slice().buffer)
const bytes=s=>new Uint8Array(wx.base64ToArrayBuffer(s))
function encode(obj){
 const s=unescape(encodeURIComponent(JSON.stringify(obj)))
 const arr=new Uint8Array(s.length)
 for(let i=0;i<s.length;i++)arr[i]=s.charCodeAt(i)
 return arr
}
function decode(a){
 if(!a)throw Error()
 let s=''
 for(let i=0;i<a.length;i+=4096)s+=String.fromCharCode.apply(null,a.subarray(i,i+4096))
 return JSON.parse(decodeURIComponent(escape(s)))
}
async function exchange(route,body,session){
 const random=await new Promise((ok,no)=>wx.getRandomValues({length:56,success:r=>ok(new Uint8Array(r.randomValues)),fail:()=>no(Error('请升级微信再试'))}))
 const p=nacl.box.keyPair.fromSecretKey(random.slice(0,32)),nonce=random.slice(32),server=bytes(cfg.key)
 const cipher=nacl.box(encode({route,body,session,time:Date.now()}),nonce,server,p.secretKey)
 return new Promise((resolve,reject)=>wx.request({url:cfg.url,method:'POST',timeout:110000,data:{pk:b64(p.publicKey),nonce:b64(nonce),cipher:b64(cipher)},success:r=>{
 try{if(r.statusCode!==200)throw Error()
 resolve(decode(nacl.box.open(bytes(r.data.cipher),bytes(r.data.nonce),server,p.secretKey)))}
 catch{reject(Error('联调校验失败，请核对手机地址和时间'))}
 },fail:()=>reject(Error('请检查 Wi-Fi、微信本地网络权限和电脑联调服务'))}))
}
module.exports={exchange}

