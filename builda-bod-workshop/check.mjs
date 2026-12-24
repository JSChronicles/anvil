import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {runInNewContext} from 'node:vm'
const script=readFileSync('builda-bod-workshop.html','utf8').split('<script>')[1].split('</script>')[0]
const fields={}
const getElementById=id=>fields[id]??={select(){},replaceChildren(){},append(){},style:{}}
getElementById('weight').value='225'
getElementById('reps').value='5'
getElementById('lift').value='Bench press'
const localStorage={}
const run=(options={})=>runInNewContext(script+"\nwasm",{WebAssembly,...options,document:{getElementById,body:{classList:{toggle(){}}},createElement:()=>({append(){}})},performance,atob,localStorage,matchMedia:()=>({matches:true}),cancelAnimationFrame(){},navigator:{},confirm:()=>true})
const rust=run()
assert.ok(rust.memory instanceof WebAssembly.Memory, 'Expected the embedded WASM module to load')
assert.match(fields.plates.innerHTML,/2 × 45 lb/)
assert.ok(!fields.art.innerHTML.includes('NaN'))
fields.plus.onclick()
assert.match(fields.plates.innerHTML,/1 × 2.5 lb/)
fields.order.onclick()
assert.match(fields.plates.innerHTML,/2.5 lb.*45 lb/)
fields.log.onclick()
run()
assert.match(fields.graph.innerHTML,/230 lb/)
fields.weight.value=226
fields.weight.oninput()
assert.equal(fields.log.disabled,true)
fields.lift.value='Back squat'
fields.lift.onchange()
assert.equal(fields.share.disabled,true)
fields.lift.value='Bench press'
fields.lift.onchange()
await fields.share.onclick()
assert.match(fields.copy.value,/230 lb × 5/)
console.log('Offline bundle checks passed')



fields.weight.value='225'
const fallback=run({WebAssembly:undefined})
assert.equal(fields.startup.hidden,true)
for(let w=0;w<=800;w++)assert.equal(fallback.iron_load(w),rust.iron_load(w))
for(let x=0;x<=214;x++)assert.ok(Math.abs(fallback.iron_drop(x/195,.8,45)-rust.iron_drop(x/195,.8,45))<1e-10)
const initial=fields.art.innerHTML
fields.plus.onclick()
assert.match(fields.plates.innerHTML,/1 × 2.5 lb/)
assert.notEqual(fields.art.innerHTML,initial)
fields.minus.onclick()
assert.equal(fields.art.innerHTML,initial)
console.log('Mobile fallback checks passed')
