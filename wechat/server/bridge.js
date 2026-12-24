(()=>{
const print=window.print.bind(window)
let running=false
window.print=async()=>{
 if(!/^\/care-admin\/users\/\d+$/.test(location.pathname)||!(window.__wxjs_environment==='miniprogram'||/miniProgram/i.test(navigator.userAgent)))return print()
 if(running)return
 running=true
 const note=document.createElement('div')
 note.style.cssText='position:fixed;top:10%;left:10%;right:10%;padding:16px;background:#103452;color:white;z-index:999999;text-align:center'
 note.textContent='正在生成当前报告 PDF…';document.body.append(note)
 try{
 const val=id=>document.getElementById(id)?.value
 const r=await fetch('/__wx/export',{method:'POST',headers:{Authorization:'Bearer '+localStorage.getItem('access_token'),'Content-Type':'application/json'},body:JSON.stringify({
 uid:location.pathname.split('/').pop(),test:new URLSearchParams(location.search).get('test')==='1',period:val('management-report-period'),sid:val('management-session')})})
 if(!r.ok)throw Error()
 const {ticket}=await r.json()
 wx.miniProgram.navigateTo({url:'/pages/pdf/index?ticket='+ticket,fail:()=>alert('请在小程序内重新打开报告')})
 }catch{alert('生成失败，请确认登录和报告状态后重试')}finally{note.remove();running=false}
}
})()
