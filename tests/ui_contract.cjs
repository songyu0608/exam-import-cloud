// Test the browser script against the real local HTTP API; no visual layout assertions.
const {readFileSync}=require('node:fs');
const vm=require('node:vm');
const crypto=require('node:crypto');
const assert=require('node:assert/strict');
const script=readFileSync('app/index.html','utf8').split('<script>')[1].split('</script>')[0];
const port=Number(process.argv[2] || 8765);
assert(Number.isInteger(port) && port > 0 && port <= 65535);
const sample=new Blob([readFileSync('samples/errors.json')]);
let click;
const results={children:[],replaceChildren(){this.children=[]},append(x){this.children.push(x)}};
const controls={'form':{addEventListener(_,cb){click=cb}},'input':{files:[sample],addEventListener(){}},
  'button':{disabled:false},'#status':{textContent:''},'#results':results,
  '#report-download':{hidden:true},'#report-link':{removeAttribute(name){delete this[name]}}};
vm.runInNewContext(script,{crypto,document:{querySelector:s=>controls[s],createElement:()=>({})},
  fetch:(url,opts)=>fetch('http://127.0.0.1:'+port+url,opts),setTimeout});
(async()=>{
  await click({preventDefault(){}});
  assert.equal(controls['#status'].textContent,'4問を確認 / エラー 3件');
  assert.deepEqual(results.children.map(x=>x.textContent),[
    '2番：問題IDが重複しています','3番：正解の指定がありません','4番：正解番号が選択肢の範囲外です']);
  assert.equal(controls.button.disabled,false);
  assert.equal(controls['#report-download'].hidden,false);
  console.log('UI script: uploaded the sample and rendered exactly 3 error rows');
})().catch(e=>{console.error(e);process.exitCode=1});
