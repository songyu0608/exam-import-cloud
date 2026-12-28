// Resume tests use local HTTP except during the first polling window.
// Input rejection tests can supply a POST response instead.
const {readFileSync}=require('node:fs');
const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const crypto=require('node:crypto');
const script=readFileSync('app/index.html','utf8').split('<script>')[1].split('</script>')[0];
const sample=new Blob([readFileSync('samples/errors.json')]);
const port=Number(process.argv[2] || 8765);
assert(Number.isInteger(port) && port > 0 && port <= 65535);
const base='http://127.0.0.1:'+port;

function setup(fault){
  let submit,change,interrupted=true;
  const posts=[],gets=[];
  const results={rows:[],replaceChildren(){this.rows=[]},append(x){this.rows.push(x.textContent)}};
  const controls={
    form:{addEventListener(_,cb){submit=cb}},
    input:{files:[sample],addEventListener(type,cb){if(type==='change')change=cb}},
    button:{disabled:false,textContent:'チェックする'},'#status':{},'#results':results,
    '#report-download':{hidden:true},'#report-link':{removeAttribute(name){delete this[name]}}
  };
  async function request(path,options){
    if(options.method==='POST'){
      const post={key:options.headers['Idempotency-Key']};
      posts.push(post);
      if(fault instanceof Response) return fault.clone();
      const response=await fetch(base+path,options);
      assert.equal(response.status,202);
      post.id=(await response.clone().json()).id;
      return response;
    }
    const id=path.split('/').at(-1);
    gets.push(id);
    if(interrupted){
      if(fault==='offline') throw new TypeError('temporary connection loss');
      if(fault==='queued') return Response.json({id,state:'queued'});
      if(fault==='expired') return Response.json({error:'NOT_FOUND'},{status:404});
      if(fault==='failed') return Response.json({id,state:'failed'});
      if(typeof fault==='function') return Response.json({id,state:'completed',report:fault()});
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
    select(file=new Blob([sample])){controls.input.files=[file];change()}
  };
}

for(const [size,reason] of [[0,/空/],[256001,/256,000バイト以下/]]){
  test(size+' bytes: show input guidance without uploading',async()=>{
    const ui=setup();
    ui.select(new Blob([new Uint8Array(size)]));
    await ui.click();
    assert.equal(ui.posts.length,0);
    assert.equal(ui.gets.length,0);
    assert.match(ui.controls['#status'].textContent,reason);
    assert.doesNotMatch(ui.controls['#status'].textContent,/再試行/);
    assert.equal(ui.controls.input.value,'');
    assert.equal(ui.controls.button.disabled,false);
  });
}

test('exactly 256000 bytes can be submitted',async()=>{
  const ui=setup();
  ui.select(new Blob([sample,' '.repeat(256000-sample.size)]));
  await ui.click();
  assert.equal(ui.posts.length,1);
  assert.equal(ui.controls['#status'].textContent,'4問を確認 / エラー 3件');
});

for(const [response,reason] of [
  [Response.json({error:'INVALID_BODY'},{status:400}),/送信内容/],
  [Response.json({error:'LENGTH_REQUIRED'},{status:411}),/送信内容/],
  [Response.json({error:'FILE_SIZE'},{status:413}),/256,000バイト/],
  [new Response('Payload Too Large',{status:413}),/256,000バイト/],
  [new Response(null,{status:415}),/送信内容/],
  [new Response(null,{status:422}),/送信内容/],
  [Response.json({error:'IDEMPOTENCY_CONFLICT'},{status:409}),/前回と異なります/]
]){
  test('POST '+response.status+' ('+(response.headers.get('content-type') || 'empty')+'): reselect without retry',async()=>{
    const ui=setup(response);
    await ui.click();
    assert.equal(ui.posts.length,1);
    assert.equal(ui.gets.length,0);
    const message=ui.controls['#status'].textContent;
    assert.match(message,reason);
    assert.match(message,/選び直して/);
    assert.doesNotMatch(message,/再試行/);
    if(response.status!==409) assert.equal(ui.controls.input.value,'');
    assert.equal(ui.controls.input.disabled,false);
    assert.equal(ui.controls.button.disabled,false);
  });
}

for(const fault of ['offline','queued']){
  test('GET interruption: '+fault+' -> resume without POST',async()=>{
    const ui=setup(fault);
    await ui.click();
    assert.equal(ui.posts.length,1);
    assert.equal(ui.gets.length,fault==='offline'?1:30);
    assert.equal(ui.controls.button.disabled,false);
    assert.equal(ui.results.rows.length,0);
    assert.equal(ui.controls['#report-download'].hidden,true);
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
    assert.equal(ui.controls['#report-download'].hidden,false);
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
  assert.equal(ui.controls['#report-download'].hidden,true);
  assert.equal(ui.controls.button.textContent,'新しくチェックする');
  ui.reconnect();
  await ui.click();
  assert.equal(ui.posts.length,2);
  assert.notEqual(ui.posts[1].key,ui.posts[0].key);
  assert.notEqual(ui.posts[1].id,ui.posts[0].id);
  assert.equal(ui.results.rows.length,3);
});

test('failed jobs have no downloadable report',async()=>{
  const ui=setup('failed');
  await ui.click();
  assert.match(ui.controls['#status'].textContent,/失敗/);
  assert.equal(ui.controls['#report-download'].hidden,true);
  assert.equal(ui.controls['#report-link'].href,undefined);
});

test('invalid reports are never displayed or exported, and can be retrieved again',async()=>{
  for(const report of [
    {count:1,errors:[{item:1,code:'INVALID_ID'},{item:1,code:'synthetic-secret'}]},
    {count:1,errors:[{item:'synthetic-secret',code:'INVALID_ID'}]},
    {count:'synthetic-secret',errors:[]},
    {count:1,errors:[{item:2,code:'INVALID_ID'}]},
    {count:0,errors:[]}
  ]){
    const ui=setup(()=>report);
    await ui.click();
    assert.equal(ui.results.rows.length,0);
    assert.equal(ui.controls['#report-download'].hidden,true);
    assert.equal(ui.controls['#report-link'].href,undefined);
    assert.equal(ui.controls.button.textContent,'結果の取得を再開');
    ui.reconnect();
    await ui.click();
    assert.equal(ui.posts.length,1);
    assert.equal(ui.controls['#report-download'].hidden,false);
  }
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

test('a stale file read asks for reselection before any POST',async()=>{
  const ui=setup();
  ui.select({size:sample.size,async arrayBuffer(){throw Error('file changed')}});
  await ui.click();
  assert.equal(ui.posts.length,0);
  assert.equal(ui.gets.length,0);
  assert.match(ui.controls['#status'].textContent,/選び直して/);
  assert.equal(ui.controls.input.value,'');
  ui.select();
  await ui.click();
  assert.equal(ui.posts.length,1);
  assert.equal(ui.controls['#status'].textContent,'4問を確認 / エラー 3件');
});

test('replacing the File without a change event keeps resume GET-only',async()=>{
  const ui=setup('offline');
  await ui.click();
  const first=ui.posts[0];
  ui.controls.input.files=[new Blob([sample])];
  assert.equal(ui.controls.button.textContent,'結果の取得を再開');
  ui.reconnect();
  await ui.click();
  assert.equal(ui.posts.length,1);
  assert.deepEqual([...new Set(ui.gets)],[first.id]);
  assert.equal(ui.controls['#status'].textContent,'4問を確認 / エラー 3件');
});
