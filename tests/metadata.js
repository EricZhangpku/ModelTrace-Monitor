const vm=require('node:vm'),fs=require('node:fs'),assert=require('node:assert/strict')
const source=fs.readFileSync('probe/preflight.js','utf8')
async function simulate(type,effort,tier,usage,model='gpt-1'){
 const results=[{}, {account:{type}}, {data:[{model,defaultServiceTier:tier,supportedReasoningEfforts:[{reasoningEffort:effort}]}]}, {rateLimits:{primary:{usedPercent:usage}}}]
 const messages=[]
 const cli={stdin:{write:s=>messages.push(JSON.parse(s).method),end(){}},kill(){}}
 const modules={'node:child_process':{spawn:()=>cli},'node:fs':{mkdirSync(){},copyFileSync(){}},
 'node:readline':{createInterface:async function*(){for(const [i,result] of results.entries())yield JSON.stringify({id:i+1,result})}}}
 let output=null
 await vm.runInNewContext(source,{console:{log:v=>output=v},process:{umask(){},env:{},argv:['node','xhigh','gpt-1']},require:key=>modules[key]})
 assert(messages.every(k=>['initialize','initialized','account/read','model/list','account/rateLimits/read'].includes(k)))
 return output
}
;(async()=>{
 assert.equal(await simulate('chatgpt','xhigh',null,20),'ready')
 assert.equal(await simulate('other','xhigh',null,20),'login_required')
 assert.equal(await simulate('chatgpt','high',null,20),'effort_unavailable')
 assert.equal(await simulate('chatgpt','xhigh','priority',20),'priority_default')
 assert.equal(await simulate('chatgpt','xhigh',null,100),'rate_limit')
 assert.equal(await simulate('chatgpt','xhigh',null,null),'quota_unknown')
 assert.equal(await simulate('chatgpt','xhigh',null,10,'other'),'model_unavailable')
})().catch(e=>{console.error(e);process.exitCode=1})
