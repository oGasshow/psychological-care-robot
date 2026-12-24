Page({
 data:{src:''},
 onLoad(){const app=getApp();if(!app.preview){wx.navigateBack();return}
 this.setData({src:app.globalData.origin+app.preview});app.preview=null},
 error(){wx.showToast({title:'请返回后重新打开报告',icon:'none'})}
})
