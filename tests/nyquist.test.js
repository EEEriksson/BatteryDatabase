const test = require('node:test')
const assert = require('node:assert/strict')
const {
  project, navigate, range, gesture, selection, boxRange, prepareSpectra, spectrumBounds, readSpectra
} = require('../app/nyquist.js')

const frame = {left:64, top:13, w:600, h:300}

function near(actual, expected) {
  assert.ok(Math.abs(actual-expected) < 1e-9, `Expected ${expected}, got ${actual}`)
}

test('independent axes fill the plot and display positive −Im(Z) upwards', () => {
  const region = range(-5,15,-18,12,false)
  assert.deepEqual(region,{cx:5,cy:-3,dx:20,dy:30,equal:false})
  const view = project(region,frame)
  near(view.x(-5),64)
  near(view.x(15),664)
  near(view.y(-18),313)
  near(view.y(12),13)
  const zero = view.unproject({x:214,y:133})
  near(zero.x,0)
  near(zero.y,0)
})

test('equal scales expand the shorter axis around the same center on resize', () => {
  const region = range(5,25,-12,8,true)
  const wide = project(region,frame)
  near(wide.dx,40)
  near(wide.dy,20)
  near(wide.x(15),364)
  near(wide.y(-2),163)
  const tall = project(region,{...frame,w:300,h:600})
  near(tall.dx,20)
  near(tall.dy,40)
  near(tall.x(15),214)
  near(tall.y(-2),313)
})

test('fractional wheel zoom keeps the location under the cursor fixed', () => {
  const view = project(range(1,11,-7,3,true),frame)
  const cursor = {x:543.5,y:254.25}
  const point = view.unproject(cursor)
  const zoomed = project(navigate(view,cursor,cursor,1.35),frame)
  assert.equal(zoomed.equal,true)
  near(zoomed.dx,view.dx/1.35)
  near(zoomed.dy,view.dy/1.35)
  near(zoomed.x(point.x),cursor.x)
  near(zoomed.y(point.y),cursor.y)
  const restored = project(navigate(zoomed,cursor,cursor,1/1.35),frame)
  for (const key of ['cx','cy','dx','dy']) near(restored[key],view[key])
})

test('drag and pinch carry a point with the gesture while preserving independent scales', () => {
  const view = project(range(20,50,-20,5,false),frame)
  const from = {x:240,y:201}, to = {x:320,y:105}
  const point = view.unproject(from)
  for (const factor of [1,2.5]) {
    const moved = project(navigate(view,from,to,factor),frame)
    assert.equal(moved.equal,false)
    near(moved.dx,view.dx/factor)
    near(moved.dy,view.dy/factor)
    near(moved.x(point.x),to.x)
    near(moved.y(point.y),to.y)
  }
})

test('invalid manual limits cannot produce a viewport', () => {
  for (const [a,b] of [[2,2],[5,-2],[NaN,1],[0,Infinity],[-Infinity,2],[-1e308,1e308]]) {
    assert.equal(range(a,b,-1,1,false),null)
    assert.equal(range(-1,1,a,b,true),null)
  }
})

test('a two-finger pinch tracks its moving midpoint and changes into a single-finger pan', () => {
  const view = project(range(1,11,-7,3,true),frame)
  const fingers = new Map([[1,{x:300,y:150}],[2,{x:400,y:150}]])
  const from = gesture(fingers.values())
  fingers.set(2,{x:500,y:150})
  const to = gesture(fingers.values())
  const next = project(navigate(view,from,to,to.distance/from.distance),frame)
  near(next.dx,view.dx/2)
  near(next.x(view.unproject({x:350,y:150}).x),400)
  fingers.delete(2)
  assert.deepEqual(gesture(fingers.values()),{x:300,y:150,distance:1})
})

test('box zoom supports reverse drags, negative values and dragging outside the frame', () => {
  const view = project(range(-10,10,-10,10,false),frame)
  const start = {x:514,y:238}
  const box = selection(frame,start,{x:214,y:88})
  assert.deepEqual(boxRange(view,box),range(-5,5,-5,5,false))
  const clipped = selection(frame,start,{x:-20,y:600})
  assert.deepEqual(boxRange(view,clipped),range(-10,5,-10,-5,false))
  assert.equal(boxRange(view,selection(frame,start,{x:516,y:285})),null)
})

const tests = ['a','b','c'].map(pair_id=>({pair_id,experiment_name:pair_id+'.mat'}))
const small = {real:[.04,.02],imag:[-.005,.01],frequency_hz:[100,1]}
const large = {real:[5],imag:[-3],frequency_hz:null}

test('comparison keeps traces in selection order with a shared scale and distinct colors', () => {
  const {unit,series} = prepareSpectra([
    {test:tests[0],index:0,data:small},
    {test:tests[2],index:2,data:large}
  ],true)
  assert.equal(unit,'Ω')
  assert.equal(series.length,2)
  assert.deepEqual(series[0].points.map(p=>[p.x,p.y,p.freq]),[[.04,.005,100],[.02,-.01,1]])
  assert.deepEqual(series[1].points.map(p=>[p.x,p.y]),[[5,3]])
  assert.notEqual(series[0].color,series[1].color)
  for(const trace of series){
    assert.ok(trace.color)
    assert.ok(trace.points.every(p=>p.color===trace.color))
  }
})

test('sub-ohm comparisons use milliohms and single-test plots retain their frequency gradient', () => {
  const entries = [
    {test:tests[0],index:0,data:small},
    {test:tests[1],index:1,data:{real:[.015],imag:[-.008],frequency_hz:null}}
  ]
  const {unit,series} = prepareSpectra(entries,true)
  assert.equal(unit,'mΩ')
  assert.deepEqual(series.map(s=>s.points.map(p=>[p.x,p.y])),[[[40,5],[20,-10]],[[15,8]]])
  const {points} = prepareSpectra([entries[0]],false).series[0]
  assert.notEqual(points[0].color,points[1].color)
  assert.deepEqual(points.map(p=>[p.x,p.y,p.freq]),[[40,5,100],[20,-10,1]])
})

test('fit covers all visible points with padding and can isolate a single point', () => {
  const points = [{x:2,y:-8},{x:12,y:4}]
  const all = spectrumBounds(points)
  assert.equal(all.equal,true)
  near(all.cx,7)
  near(all.cy,-2)
  assert.ok(all.dx>10 && all.dy>12)
  const one = spectrumBounds(points.slice(1))
  near(one.cx,12)
  near(one.cy,4)
  for(const span of [one.dx,one.dy]) assert.ok(span>0 && Number.isFinite(span))
})

test('the isolated reader gets one request at a time and a failed file keeps its original index', async () => {
  const {signal} = new AbortController()
  const calls = []
  let active=0, peak=0
  async function request(url,options){
    calls.push([url,options.signal===signal])
    peak=Math.max(peak,++active)
    await Promise.resolve()
    active--
    if(url==='/tests/b/impedance') throw Error('Unsupported file')
    return url==='/tests/a/impedance' ? small : large
  }
  const {entries,failures} = await readSpectra(tests,request,signal,()=>{})
  assert.deepEqual(calls,tests.map(t=>['/tests/'+t.pair_id+'/impedance',true]))
  assert.equal(peak,1)
  assert.deepEqual(entries.map(e=>[e.index,e.test,e.data]),[[0,tests[0],small],[2,tests[2],large]])
  assert.deepEqual(failures.map(e=>[e.index,e.test]),[[1,tests[1]]])
})

test('canceling a comparison stops subsequent MAT reads', async () => {
  const controller = new AbortController()
  const calls = []
  async function request(url){
    calls.push(url)
    controller.abort()
    throw controller.signal.reason
  }
  try {
    await readSpectra(tests,request,controller.signal,()=>{})
  } catch(error) {
    assert.equal(error.name,'AbortError')
  }
  assert.deepEqual(calls,['/tests/a/impedance'])
})
