
const fs=require('fs'),root=require('path').resolve(__dirname,'../frontend')+'/',dep=require('module').createRequire(root+'package.json'),ts=dep('typescript')
const src=fs.readFileSync(__dirname+'/../frontend/src/components/care-report-template.tsx','utf8')
const js=ts.transpileModule(src,{compilerOptions:{jsx:ts.JsxEmit.ReactJSX,module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText
const out={}
new Function('require','exports',js)(id=>id==='@/lib/care-api'?{date:v=>new Date(v).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'})}:dep(id),out)
module.exports=function(value){const body=dep('react-dom/server').renderToStaticMarkup(dep('react').createElement(out.Report,{value,audience:'care_team'}))
return '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>忠国心理疏导机器人 · 评估报告</title><link rel="stylesheet" href="/care.css"><style>*{box-sizing:border-box}body{font-family:Microsoft YaHei,sans-serif;margin:0;color:#173959}nav{padding:16px;background:#103452;color:white;font-size:14px}nav a{float:right;color:white} @media screen{body{background:#f1f6fa}article.template-report{max-width:900px;margin:auto;background:white;padding:12px;width:100%;min-width:0}}@media screen and (max-width:650px){.template-report .pdf-pair{display:block}.pdf-panel{margin-bottom:12px}.pdf-scale-table{table-layout:fixed;width:100%;word-break:break-all}.pdf-scale-table :is(th,td){padding:4px;font-size:11px}.template-report svg{width:100%;height:auto}.template-report .pdf-report-heading h1{font-size:21px}}@media print{nav{display:none}body{print-color-adjust:exact}}</style><body><nav>忠国智能　/　评估报告</nav><main class="care-main">'+body+'</main></body></html>'
}

