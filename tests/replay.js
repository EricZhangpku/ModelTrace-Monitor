const fs = require('fs'), os=require('os'), http=require('http'), assert=require('assert/strict')
const {spawn,execFileSync}=require("child_process")
const [op,model,effort]=process.argv.slice(1)
assert.deepEqual(Object.keys(os.networkInterfaces()),["lo"])
assert.equal(process.getuid(),1000)
assert.equal(fs.existsSync('/var/run/docker.sock'),false)
assert.equal(fs.existsSync('/vault/auth.json'),false)
assert.equal(fs.readdirSync('/vault').length,0)
assert.deepEqual(Object.keys(process.env).filter(k=>/TOKEN|KEY$|AUTH|OPENAI|CODEX|PROXY/i.test(k)),[])
assert.equal(process.env.HOME,'/home/node')
assert.equal(fs.existsSync('/tmp/work'),false)
assert.equal(fs.existsSync('/home/node/.codex'),false)
fs.mkdirSync('/tmp/work')
fs.mkdirSync('/home/node/.codex')
fs.writeFileSync('/tmp/work/sentinel','test')
fs.writeFileSync('/home/node/.codex/sentinel','test')
process.env.CODEX_HOME='/home/node/.codex'
process.chdir('/tmp/work')
assert.equal(execFileSync('codex',['--version'],{encoding:'utf8'}).trim(),'codex-cli 0.177.3')
if(op==="check"){
 console.log('codex-cli 0.177.3');process.exit(0)
}
assert.equal(op,'sample')
const prompt=fs.readFileSync(0,'utf8')
let count=0
const server=http.createServer((req,res)=>{
 assert.equal(req.headers.authorization,undefined)
 assert.equal(req.headers.cookie,undefined)
 assert.equal(req.url,'/v1/responses')
 assert.equal(req.method,'POST')
 let body=""
 req.on('data',c=>body+=c)
 req.on('end',()=>{
   const b=JSON.parse(body)
   assert.equal(b.model,model)
   assert.equal(b.reasoning.effort,effort)
   assert.notEqual(b.service_tier,'priority')
   assert(!(b.tools??[]).some(t=>/shell|exec_command|web_search|spawn_agent|modeltrace/i.test(t.name||t.type)))
   const question=b.input.filter(i=>i.role==='user').at(-1).content.at(-1).text
   assert.equal(question.trim(),prompt.trim())
   assert.equal(++count,1)
   const answer=Array.from({length:320},(_,i)=>String(i+1)).join(' ')
   const response={id:'resp_test',object:'response',status:'in_progress',output:[]}
   const item={id:'msg_test',type:'message',role:'assistant',content:[{type:'output_text',text:answer}]}
   const events=[{type:'response.created',response},{type:'response.output_item.done',output_index:0,item},{type:'response.completed',response:{...response,status:'completed',output:[item],usage:{input_tokens:10,output_tokens:2,total_tokens:12}}}]
   res.writeHead(200,{'Content-Type':'text/event-stream'})
   for(const ev of events) res.write("event: "+ev.type+"\ndata: "+JSON.stringify(ev)+"\n\n")
   res.end()
 })
})
server.listen(0,'127.0.0.1',()=>{
 const script=fs.readFileSync('/entry.sh','utf8')
 const start=script.indexOf('codex exec '),end=script.indexOf(' ;;',start)
 assert(start>0&&end>start)
 const call=script.slice(start,end)
 assert(call.includes('model_provider="openai"'))
 const name='model_providers.offline'
 const flags=['model_provider="offline"',name+'.name="Loopback"',name+'.base_url="http://127.0.0.1:'+server.address().port+'/v1"',name+'.wire_api="responses"',name+'.requires_openai_auth=false',name+'.request_max_retries=0',name+'.stream_max_retries=0','analytics.enabled=false','feedback.enabled=false']
 const line=call.replace("-c 'model_provider=\"openai\"'",flags.map(f=>"-c '"+f+"'").join(" "))
 const proc=spawn('/bin/sh',['-c',line,'offline','sample',model,effort],{stdio:['pipe','pipe','pipe']})
 proc.stdin.end(prompt)
 proc.stdout.pipe(process.stdout)
 let err=''
 proc.stderr.on('data',c=>err+=c)
 proc.on('exit',(code)=>{
    if(code||count!==1)console.error('local replay failed',code,count,err.slice(-500))
    else console.error("verified replay",os.hostname(),count)
    server.close()
    process.exitCode=code||Number(count!==1)
 })
})
