// The trusted client handles authentication. Return only non-identifying availability flags.
const fs = require('node:fs')
const {spawn} = require('node:child_process')
const readline = require('node:readline')
const [effort, ...requested] = process.argv.slice(1)
process.umask(0o077)
process.env.CODEX_HOME='/home/node/.codex'
fs.mkdirSync(process.env.CODEX_HOME,{recursive:true})
fs.copyFileSync('/vault/auth.json',process.env.CODEX_HOME+'/auth.json')
const cli=spawn('codex',['app-server','--stdio'],{stdio:['pipe','pipe','ignore']})
const lines=readline.createInterface({input:cli.stdout})[Symbol.asyncIterator]()
let id=0
function send(body){cli.stdin.write(JSON.stringify(body)+'\n')}
async function rpc(method,params){
    send({id:++id,method,params})
    while(true){
        const line=await lines.next()
        if(line.done)throw Error()
        const r=JSON.parse(line.value)
        if(r.id===id){
            if(!r.result||r.error)throw Error()
            return r.result
        }
    }
}
async function check(){
    await rpc('initialize',{clientInfo:{name:'modeltrace_monitor',version:'0.2.0'}})
    send({method:'initialized',params:{}})
    const account=(await rpc('account/read',{refreshToken:false})).account
    if(account?.type!=='chatgpt')return 'login_required'
    const missing=new Set(requested)
    let cursor
    do{
        const page=await rpc('model/list',{includeHidden:true,limit:200,...(cursor?{cursor}:{})})
        for(const model of page.data){
            if(!missing.has(model.model))continue
            if(['priority','fast'].includes(model.defaultServiceTier))return 'priority_default'
            if(!model.supportedReasoningEfforts?.some(e=>e.reasoningEffort===effort))return 'effort_unavailable'
            missing.delete(model.model)
        }
        cursor=page.nextCursor
    }while(cursor && missing.size)
    if(missing.size)return 'model_unavailable'
    const meta=await rpc('account/rateLimits/read',{})
    const limits=meta.rateLimits
    const windows=[limits?.primary,limits?.secondary].filter(Boolean)
    if(meta.ordinaryUsageAllowed===false||windows.some(w=>w.usedPercent>=100))return 'rate_limit'
    if(!windows.length||!windows.every(w=>Number.isFinite(w.usedPercent)&&w.usedPercent>=0))return 'quota_unknown'
    return 'ready'
}
check().catch(()=>'metadata_unavailable').then(result=>{
    cli.stdin.end()
    cli.kill()
    console.log(result)
})
