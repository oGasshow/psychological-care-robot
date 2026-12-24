const origin=require('../../config').origin
const phone=require('../../phone')
const mobile=wx.getDeviceInfo().platform!=='devtools'
function date(s){
 if(!s)return ''
 const d=new Date(Date.parse(s)+8*3600000)
 return isNaN(+d)?s:d.toISOString().slice(0,16).replace('T',' ')
}
function initial(){return {mobile,alerts:[],pending:null,alertError:false,expanded:false,period:"session",idx:0,logged:false,username:'',password:'',test:false,q:'',student:null,rows:[],cursor:null,selected:0,detail:null,busy:false,status:'',error:''}}
Page({
 data:initial(),
 username(e){this.setData({username:e.detail.value})},
 password(e){this.setData({password:e.detail.value})},
 query(e){this.setData({q:e.detail.value})},
 onShow(){this.visible=true;this.poll()},
 onHide(){this.visible=false;clearTimeout(this.timer)},
 onUnload(){this.onHide()},
 poll(){
  clearTimeout(this.timer)
  if(!this.visible||!this.session)return
  this.loadAlerts()
  this.timer=setTimeout(()=>this.poll(),30000)
 },
 async loadAlerts(){
  const session=this.session,test=this.data.test,seq=this.seq=(this.seq||0)+1
  if(!session)return
  try{
   const r=await this.request('/alerts',{test})
   if(seq!==this.seq||session!==this.session||test!==this.data.test)return
   this.setData({alerts:r.items.map(a=>Object.assign({},a,{time:date(a.occurred_at)})),pending:r.pending_count,alertError:false})
  }catch{if(seq===this.seq&&this.session===session)this.setData({alertError:true})}
 },
 toggleAlerts(){this.setData({expanded:!this.data.expanded})},
 alertStudent(e){
  if(this.data.busy)return
  const a=this.data.alerts[e.currentTarget.dataset.index]
  if(!a)return
  this.setData({student:{user_id:a.user_id,username:a.username},period:'session',expanded:false,selected:0})
  this.reload()
 },
 confirmAlert(e){
  if(this.data.busy)return
  const a=this.data.alerts[e.currentTarget.dataset.index]
  if(!a)return
  wx.showModal({title:'确认已人工跟进？',content:'请确认已联系并核实 '+a.username+' 的情况。确认后将同步到网页管理员端。',confirmText:'已跟进',success:r=>{
   if(r.confirm)this.run('同步跟进记录',async()=>{
    await this.request('/ack',{sid:a.session_id,source_hash:a.source_hash})
    await this.loadAlerts()
   })
  }})
 },
 onLoad(){
  if(mobile)phone.exchange('/check',{}).then(r=>this.setData({connected:r.status===200})).catch(e=>this.setData({error:e.message}))
 },
 request(path,data){
  if(mobile)return phone.exchange(path,data,this.session).then(r=>{
   if(r.status===200)return r.data
   if(r.status===401&&path!=='/login')this.reset()
   throw Error(r.data.message||'请求失败')
  })
  return new Promise((resolve,reject)=>wx.request({url:origin+path,method:'POST',data,timeout:80000,
   header:{Authorization:'Bearer '+(this.session||'')},
   success:r=>{if(r.statusCode===200)return resolve(r.data)
    if(r.statusCode===401&&path!=='/login')this.reset()
    reject(Error(r.data.message||'请求失败，请重试'))},
   fail:()=>reject(Error('无法连接报告服务，请检查本地服务和服务器隧道'))}))
 },
 async run(status,fn){
  if(this.data.busy)return
  this.setData({busy:true,error:'',status})
  try{await fn()}catch(e){this.setData({error:e.message||'请重试'});wx.showToast({title:'操作未完成',icon:'none'})}
  finally{this.setData({busy:false,status:''});if(this.loading){wx.hideLoading();this.loading=false}}
 },
 login(e){
  const values=e&&e.detail&&e.detail.value
  const form=values&&typeof values==='object'?values:this.data
  const username=form.username.trim(),password=form.password
  if(!username||!password)return this.setData({error:'请输入管理员账号和密码'})
  this.run('正在登录',async()=>{
   const r=await this.request('/login',{username,password})
   this.session=r.session;this.setData({logged:true,password:'',username:'',status:'正在读取学生列表'})
   this.poll();await this.list()
  })
 },
 reset(){clearTimeout(this.timer);if(mobile){const fs=wx.getFileSystemManager();(this.files||[]).forEach(filePath=>fs.unlink({filePath,fail:()=>{}}));this.files=[]}this.session='';this.cache={};this.term='';getApp().preview=null;this.setData(initial())},
 logout(){if(this.data.busy)return;this.request('/logout',{}).catch(()=>{});this.reset()},
 async list(more=false){
  const {student,test,cursor,selected}=this.data
  if(!more){this.cache={};this.setData({rows:[],selected:0,detail:null,cursor:null})}
  const r=await this.request(student?'/sessions':'/students',{uid:student?student.user_id:0,q:this.term||'',test,cursor:more?cursor:null})
  const rows=r.items.map(item=>Object.assign({},item,{date:date(item.started_at||item.latest_at)}))
  if(student){
   const idx=Math.max(0,rows.findIndex(x=>x.recording_session_id===selected))
   for(const row of rows){
    const end=date(row.ended_at)||'时间未确认'
    row.label='第 '+row.ordinal+' 次对话 · '+row.date+' 至 '+(end.slice(0,10)===row.date.slice(0,10)?end.slice(11):end)+(test?'（演示记录）':'')
   }
   this.setData({student:r.student,idx,selected:rows[idx]?rows[idx].recording_session_id:0})
  }
  this.setData({rows:more?this.data.rows.concat(rows):rows,cursor:r.next_cursor||null})
  if(student&&(this.data.selected||this.data.period!=='session')){
   await this.reportDetail(this.data.period==='session'?this.data.selected:null)
  }
 },
 reload(){this.run('正在读取记录…',()=>this.list())},
 more(){this.run('正在加载更多…',()=>this.list(true))},
 mode(e){if(this.data.busy)return;this.setData({test:e.currentTarget.dataset.mode==='test',alerts:[],pending:null,expanded:false,alertError:false});this.poll();this.search()},
 search(){if(this.data.busy)return;this.term=this.data.q.trim();this.reload()},
 select(e){if(this.data.busy)return;this.setData({period:'session',selected:0,student:this.data.rows[e.currentTarget.dataset.index]});this.reload()},
 back(){if(this.data.busy)return;this.setData({student:null,period:"session",q:this.term||''});this.reload()},
 choose(e){
  if(this.data.busy)return
  const idx=Number(e.detail.value)
  this.setData({idx,selected:this.data.rows[idx].recording_session_id,detail:null,error:''})
  this.open({currentTarget:{dataset:{action:'summary'}}})
 },
 range(e){
  if(this.data.busy)return
  this.setData({period:e.currentTarget.dataset.period,detail:null,error:''})
  if(this.data.period!=='session'||this.data.selected)this.open({currentTarget:{dataset:{action:'summary'}}})
 },
 async reportDetail(sid){
  const period=this.data.period,uid=this.data.student.user_id
  const cacheKey=period+'-'+sid
  let d=this.cache[cacheKey]
  if(!d||Date.now()-d.time>180000){
   d=await this.request('/report',{sid,uid,test:this.data.test,period})
   d.time=Date.now()
   if(Object.keys(this.cache).length>=4)this.cache={}
   this.cache[cacheKey]=d
  }
  this.setData({detail:{score:d.score,reportId:d.reportId,confidence:d.confidence,count:d.count,range:d.range}})
  return d
 },
 open(e){
  const {id,action}=e.currentTarget.dataset,period=this.data.period
  const sid=period==='session'?Number(id||this.data.selected):null
  if(period==='session'&&!sid)return
  this.run('正在加载报告',async()=>{
   if(action!=='summary')this.loading=true
   if(action!=='summary')wx.showLoading({title:action==='pdf'?'正在生成 PDF':'正在获取报告',mask:true})
   const d=await this.reportDetail(sid)
   if(action==='summary')return
   if(mobile){await this.openPhone(d,action==='pdf');return}
   if(action==='view'){
    const r=await this.request('/preview',{doc:d.doc})
    getApp().preview=r.path;wx.navigateTo({url:'/pages/report/index'})
   }else await this.download(d)
  })
 },
 async openPhone(d,exporting){
  const r=await this.request('/pdf',{doc:d.doc})
  const file=wx.env.USER_DATA_PATH+'/'+d.name+'.pdf'
  const fs=wx.getFileSystemManager()
  await new Promise((resolve,reject)=>fs.writeFile({filePath:file,data:r.file,encoding:'base64',success:resolve,fail:()=>reject(Error('请检查手机存储空间'))}))
  this.files=this.files||[]
  this.files.push(file)
  wx.hideLoading();this.loading=false
  return new Promise((resolve,reject)=>wx.openDocument({filePath:file,fileType:'pdf',showMenu:exporting,success:resolve,fail:()=>reject(Error('报告已下载，请检查微信文档查看权限'))}))
 },
 download(d){
  return new Promise((resolve,reject)=>wx.downloadFile({
   url:origin+'/pdf/'+d.doc,header:{Authorization:'Bearer '+this.session},timeout:100000,
   success:r=>{
    if(r.statusCode===401)this.reset()
    if(r.statusCode!==200)return reject(Error('下载失败，请刷新后重试'))
    wx.hideLoading();this.loading=false
    wx.openDocument({filePath:r.tempFilePath,fileType:'pdf',showMenu:true,success:resolve,
     fail:()=>reject(Error('PDF 已下载，当前设备无法打开'))})
   },fail:()=>reject(Error('PDF 下载失败，请检查连接后重试'))
  }))
 }
})
