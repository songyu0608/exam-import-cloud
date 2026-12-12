// Run against local.py. Only the first polling window is interrupted.
// Both the POST and the final GET use the real local server.
const {readFileSync}=require('node:fs');
const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const crypto=require('node:crypto');
const script=readFileSync('app/index.html','utf8').split('<script>')[1].split('</script>')[0];
const sample=new Blob([readFileSync('samples/errors.json')]);
const base='http://127.0.0.1:8765';

function setup(fault){
  let submit,change,interrupted=true;
  const posts=[],gets=[];
  const results={rows:[],replaceChildren(){this.rows=[]},append(x){this.rows.push(x.textContent)}};
  const controls={
    form:{addEventListener(_,cb){submit=cb}},
    input:{files:[sample],addEventListener(_,cb){change=cb}},
    button:{disabled:false,textContent:'チェックする'},'#status':{},'#results':results
  };
  async function request(path,options){
    if(options.method==='POST'){
      const response=await fetch(base+path,options);
      assert.equal(response.status,202);
      const {id}=await response.clone().json();
      posts.push({id,key:options.headers['Idempotency-Key']});
      return response;
    }
    const id=path.split('/').at(-1);
    gets.push(id);
    if(interrupted){
      if(fault==='offline') throw new TypeError('temporary connection loss');
      if(fault==='queued') return Response.json({id,state:'queued'});
      if(fault==='expired') return Response.json({error:'NOT_FOUND'},{status:404});
    }
    return fetch(base+path,options);
  }
  vm.runInNewContext(script,{
    crypto,AbortSignal,fetch:request,
    document:{querySelector:s=>controls[s],createElement:()=>({})},
    setTimeout:(cb,ms)=>setTimeout(cb,interrupted?0:ms)
  });
  return {
    posts,gets,controls,results,
    click:()=>submit({preventDefault(){}}),
    reconnect(){interrupted=false},
    select(){controls.input.files=[new Blob([sample])];change()}
  };
}

for(const fault of ['offline','queued']){
  test('GET interruption: '+fault+' -> resume without POST',async()=>{
    const ui=setup(fault);
    await ui.click();
    assert.equal(ui.posts.length,1);
    assert.equal(ui.gets.length,fault==='offline'?1:30);
    assert.equal(ui.controls.button.disabled,false);
    assert.equal(ui.results.rows.length,0);
    const first=ui.posts[0],before=ui.gets.length;
    assert.ok(first.key && first.id);
    ui.reconnect();
    await ui.click();
    assert.equal(ui.posts.length,1,'resuming an accepted job must not create another job');
    assert.ok(ui.gets.length>before);
    assert.deepEqual([...new Set(ui.gets)],[first.id]);
    assert.equal(ui.controls['#status'].textContent,'4問を確認 / エラー 3件');
    assert.deepEqual(ui.results.rows,[
      '2番：問題IDが重複しています','3番：正解の指定がありません','4番：正解番号が選択肢の範囲外です']);
    assert.equal(ui.controls.button.textContent,'新しくチェックする');
    await ui.click();
    assert.equal(ui.posts.length,2);
    assert.notEqual(ui.posts[1].id,first.id);
    assert.notEqual(ui.posts[1].key,first.key);
  });
}

test('404 stops polling until the user explicitly submits a new job',async()=>{
  const ui=setup('expired');
  await ui.click();
  assert.equal(ui.posts.length,1);
  assert.equal(ui.gets.length,1);
  assert.match(ui.controls['#status'].textContent,/期限切れ/);
  assert.equal(ui.controls.button.textContent,'新しくチェックする');
  ui.reconnect();
  await ui.click();
  assert.equal(ui.posts.length,2);
  assert.notEqual(ui.posts[1].key,ui.posts[0].key);
  assert.notEqual(ui.posts[1].id,ui.posts[0].id);
  assert.equal(ui.results.rows.length,3);
});

test('a new file selection abandons the paused job',async()=>{
  const ui=setup('offline');
  await ui.click();
  ui.select();
  ui.reconnect();
  await ui.click();
  assert.equal(ui.posts.length,2);
  assert.notEqual(ui.posts[1].key,ui.posts[0].key);
  assert.notEqual(ui.posts[1].id,ui.posts[0].id);
  assert.equal(ui.results.rows.length,3);
});
