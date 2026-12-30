// Plot signed complex impedance without changing the source arrays.
const nyquist = (() => {
  // Regions are in displayed impedance units. Only projection flips the screen Y direction.
  function range(x0,x1,y0,y1,equal) {
    const dx=x1-x0, dy=y1-y0
    if(!(dx>0 && dy>0 && Number.isFinite(dx) && Number.isFinite(dy))) return null
    return {cx:x0+dx/2,cy:y0+dy/2,dx,dy,equal}
  }
  function project(region,frame) {
    const {cx,cy,equal}=region, {left,top,w,h}=frame
    const units=Math.max(region.dx/w,region.dy/h)
    const dx=equal ? w*units : region.dx, dy=equal ? h*units : region.dy
    const x=v=>left+w/2+(v-cx)/dx*w
    const y=v=>top+h/2-(v-cy)/dy*h
    const unproject=p=>({x:cx+(p.x-left-w/2)/w*dx,y:cy-(p.y-top-h/2)/h*dy})
    return {cx,cy,dx,dy,equal,...frame,x,y,unproject}
  }
  function navigate(view,from,to,factor) {
    const anchor=view.unproject(from)
    const {left,top,w,h,equal}=view, dx=view.dx/factor, dy=view.dy/factor
    return {cx:anchor.x-(to.x-left-w/2)/w*dx, cy:anchor.y+(to.y-top-h/2)/h*dy,dx,dy,equal}
  }
  const clamp=(n,min,max)=>Math.min(max,Math.max(min,n))
  function gesture([a,b]) {
    return b ? {x:(a.x+b.x)/2,y:(a.y+b.y)/2,distance:Math.max(1,Math.hypot(a.x-b.x,a.y-b.y))}
      : {...a,distance:1}
  }
  function selection({left,top,w,h},start,at) {
    const x=clamp(at.x,left,left+w), y=clamp(at.y,top,top+h)
    return {x:Math.min(start.x,x),y:Math.min(start.y,y),
      width:Math.abs(start.x-x),height:Math.abs(start.y-y)}
  }
  function boxRange(view,box) {
    if(Math.min(box.width,box.height)<5) return null
    const a=view.unproject(box), b=view.unproject({x:box.x+box.width,y:box.y+box.height})
    return range(a.x,b.x,b.y,a.y,view.equal)
  }
  function tickStep(unitsPerPixel,spacing) {
    const target=unitsPerPixel*spacing
    const power=10**Math.floor(Math.log10(target))
    return ([1,2,2.5,5,10].find(v=>v*power>=target) || 10)*power
  }
  if(typeof document==='undefined'){
    module.exports={project,navigate,range,gesture,selection,boxRange}
    return
  }

  const byId = id => document.getElementById(id)
  const plot = byId('plot'), panel = byId('spectrum'), status = byId('plotStatus')
  const detail = byId('detail')
  const axisForm=byId('axisForm'), inputs=axisForm.querySelectorAll('input[type=number]')
  const pointers=new Map()
  let controller, points, unit, bounds, minSpan, maxSpan, region, view, frame, marker, chosen, pending, boxStart

  function svg(tag, attributes, parent=plot, text) {
    const node = document.createElementNS('http://www.w3.org/2000/svg',tag)
    for (const [k,v] of Object.entries(attributes)) node.setAttribute(k,v)
    if (text !== undefined) node.textContent = text
    parent.append(node)
    return node
  }
  const fmt = (n, precision=6) => String(+n.toPrecision(precision)).replace('-', '−')
  const hz = n => n >= 1000 ? fmt(n/1000)+' kHz' : fmt(n)+' Hz'
  function color(t) {
    const low=[101,64,200], mid=[33,111,208], high=[0,132,117]
    const [a,b,x] = t < .5 ? [low,mid,t*2] : [mid,high,t*2-1]
    return 'rgb('+a.map((v,i)=>Math.round(v+(b[i]-v)*x)).join(',')+')'
  }

  function inside({x,y}) {
    const {left,top,w,h}=frame
    return x>=left && x<=left+w && y>=top && y<=top+h
  }
  const center=()=>({x:frame.left+frame.w/2,y:frame.top+frame.h/2})
  const pixel=p=>({x:view.x(p.x),y:view.y(p.y)})
  function nearest(at) {
    let best=Infinity, index=-1
    for(let i=0;i<points.length;i++){
      const p=pixel(points[i])
      if(!inside(p)) continue
      const distance=(at.x-p.x)**2+(at.y-p.y)**2
      if(distance<best){best=distance; index=i}
    }
    return index
  }
  function inspect(index) {
    if(index<0){
      marker.setAttribute('visibility','hidden')
      byId('reading').textContent='No points in view. Use Fit to show the full spectrum.'
      plot.setAttribute('aria-label','Nyquist diagram. No points in view.')
      return
    }
    chosen=index
    const point=points[index]
    marker.setAttribute('visibility','visible')
    marker.setAttribute('transform','translate('+view.x(point.x)+' '+view.y(point.y)+')')
    marker.setAttribute('fill',point.color)
    const fields=[
      point.freq==null ? ['Point',index+1] : ['Frequency',hz(point.freq)],
      ['Re(Z)',fmt(point.x)+' '+unit], ['−Im(Z)',fmt(point.y)+' '+unit]
    ]
    byId('reading').replaceChildren(...fields.map(([name,value])=>{
      const field=document.createElement('span'), label=document.createElement('b')
      label.textContent=name
      field.append(label,String(value))
      return field
    }))
    plot.setAttribute('aria-label','Nyquist diagram. '+fields.map(f=>f.join(' ')).join(', '))
  }

  function layout() {
    const width=plot.clientWidth
    if (!points || width<120 || !detail.open) return
    const small=width<420, left=small?68:86, top=13, w=width-left-(small?26:34)
    const heightLimit=Math.max(285,Math.min(450,window.innerHeight-395))
    const h=detail.classList.contains('plotLarge') ? Math.max(220,plot.clientHeight-top-49)
      : Math.round(Math.min(w,heightLimit,Math.max(175,w*bounds.dy/bounds.dx)))
    const height=h+top+49
    frame={left,top,w,h,width,height,small}
    plot.setAttribute('viewBox','0 0 '+width+' '+height)
    plot.style.height=height+'px'
    plot.style.fontSize=small?'10px':'12px'
    setRegion(region)
  }
  function setRegion(next) {
    const changed=region!==next
    region=next
    view=project(region,frame)
    // Opening the form can temporarily shorten the expanded plot. Keep the original limits.
    if(changed && !axisForm.hidden && !axisForm.contains(document.activeElement)) fillAxes()
    if(!pending) pending=requestAnimationFrame(draw)
  }
  function zoomLimits() {
    return {min:Math.max(view.dx,view.dy)/maxSpan,max:Math.min(view.dx,view.dy)/minSpan}
  }
  function draw() {
    pending=null
    if(!view || !detail.open) return
    const {cx,cy,dx,dy,equal,x,y,w,h,left,top,height,small}=view
    plot.replaceChildren()
    const grid=svg('g',{'stroke-width':1})
    const text=(x,y,label,extra={})=>svg('text',{x,y,'text-anchor':'middle',...extra},plot,label)
    function ticks(center,span,step,vertical){
      const start=Math.ceil((center-span/2)/step)
      const count=Math.floor((center+span/2)/step)-start+1
      for(let i=0;i<count && i<40;i++){
        const v=(start+i)*step, pixel=vertical?y(v):x(v)
        const line=vertical ? {x1:left,x2:left+w,y1:pixel,y2:pixel} : {x1:pixel,x2:pixel,y1:top,y2:top+h}
        svg('line',{...line,stroke:v===0?'#889db5':'#e4e9f1'},grid)
        const label=fmt(v,10)
        const fit=label.length>6 ? {textLength:small?40:46,lengthAdjust:'spacingAndGlyphs'} : {}
        if(vertical) text(left-7,pixel+4,label,{'text-anchor':'end',...fit})
        else text(pixel,top+h+17,label,fit)
      }
    }
    const step=tickStep(dx/w,small?46:52)
    ticks(cx,dx,step,false)
    ticks(cy,dy,equal ? step : tickStep(dy/h,38),true)
    text(left+w/2,height-5,'Re(Z) ('+unit+')',{'font-weight':600})
    text(0,0,'−Im(Z) ('+unit+')',{transform:'translate(12 '+(top+h/2)+') rotate(-90)','font-weight':600})
    const rect={x:left,y:top,width:w,height:h}
    svg('rect',{...rect,stroke:'#d6e0ea','stroke-width':1})
    svg('rect',rect,svg('clipPath',{id:'nyquistWindow'}))
    const trace=svg('g',{'clip-path':'url(#nyquistWindow)',stroke:'none'})
    // Group round stroke caps by color so even a 10,000-point pan redraws few DOM nodes.
    const markers=new Map(), line=[]
    for(const p of points){
      const pos=pixel(p), coords=pos.x.toFixed(2)+','+pos.y.toFixed(2)
      line.push(coords)
      if(inside(pos)) markers.set(p.color,(markers.get(p.color)||'')+'M'+coords+'h.01')
    }
    svg('polyline',{points:line.join(' '),stroke:'#5775b8','stroke-width':1.1,'stroke-opacity':.65},trace)
    for(const [stroke,d] of markers) svg('path',{d,stroke,'stroke-width':4.5,'stroke-linecap':'round'},trace)
    marker=svg('circle',{r:5.5,stroke:'white','stroke-width':2},trace)
    const limits=zoomLimits()
    byId('fitPlot').disabled=region===bounds
    byId('zoomOut').disabled=limits.min>=1-1e-9
    byId('zoomIn').disabled=limits.max<=1+1e-9
    byId('scaleNotice').hidden=equal
    inspect(inside(pixel(points[chosen])) ? chosen : nearest(center()))
  }

  function fillAxes() {
    const {cx,cy,dx,dy,equal}=view
    const limits=[cx-dx/2,cx+dx/2,cy-dy/2,cy+dy/2]
    inputs.forEach((input,i)=>input.value=String(+limits[i].toPrecision(12)))
    byId('equalAxes').checked=equal
    byId('axisError').textContent=''
  }
  function showAxes(open) {
    axisForm.hidden=!open
    byId('editAxes').setAttribute('aria-expanded',String(open))
    if(open) fillAxes()
  }
  byId('editAxes').onclick=()=>showAxes(axisForm.hidden)
  axisForm.oninput=()=>{byId('axisError').textContent=''}
  axisForm.onsubmit=event=>{
    event.preventDefault()
    const next=range(...Array.from(inputs,input=>input.valueAsNumber),byId('equalAxes').checked)
    const error=byId('axisError')
    if(!next){
      error.textContent='Each maximum must be greater than its minimum.'
      return
    }
    if(Math.min(next.dx,next.dy)<minSpan ||
       Math.max(next.dx,next.dy,Math.abs(next.cx-bounds.cx),Math.abs(next.cy-bounds.cy))>maxSpan){
      error.textContent='Choose a range closer to the spectrum. Each span must be between '+
        fmt(minSpan)+' and '+fmt(maxSpan)+' '+unit+'.'
      return
    }
    showAxes(false)
    setRegion(next)
    plot.focus({preventScroll:true})
  }
  function expand(large) {
    detail.classList.toggle('plotLarge',large)
    const button=byId('expandPlot')
    button.title=large ? 'Shrink diagram' : 'Expand diagram'
    button.setAttribute('aria-label',button.title)
    button.replaceChildren(icon(large?'shrink':'expand'))
    detail.scrollTop=0
    layout()
  }
  byId('expandPlot').onclick=()=>expand(!detail.classList.contains('plotLarge'))
  detail.addEventListener('cancel',event=>{
    if(detail.classList.contains('plotLarge')){
      event.preventDefault()
      expand(false)
    }
  })

  function move(from,to,factor) {
    const {min,max}=zoomLimits()
    setRegion(navigate(view,from,to,clamp(factor,Math.min(min,1),Math.max(max,1))))
  }
  function zoom(factor) {
    const point=pixel(points[chosen])
    move(factor>1 && inside(point) ? point : center(),center(),factor)
  }
  function fit() {
    setRegion(bounds)
    if(!axisForm.hidden) fillAxes()
  }
  byId('zoomIn').onclick=()=>zoom(1.5)
  byId('zoomOut').onclick=()=>zoom(1/1.5)
  byId('fitPlot').onclick=fit
  plot.onkeydown=event=>{
    if(!view || event.ctrlKey || event.altKey || event.metaKey) return
    const delta={ArrowLeft:-1,ArrowDown:-1,ArrowUp:1,ArrowRight:1}[event.key]
    if(event.key==='+' || event.key==='=') zoom(1.5)
    else if(event.key==='-') zoom(1/1.5)
    else if(event.key==='0') fit()
    else if(delta){
      chosen=clamp(chosen+delta,0,points.length-1)
      const point=pixel(points[chosen])
      if(!inside(point)) move(point,center(),1)
      else if(!pending) inspect(chosen)
    }else return
    event.preventDefault()
  }
  function local(event) {
    const rect=plot.getBoundingClientRect()
    return {x:event.clientX-rect.left,y:event.clientY-rect.top}
  }
  plot.addEventListener('wheel',event=>{
    const at=local(event)
    if(!view || pointers.size || !inside(at)) return
    event.preventDefault()
    const delta=event.deltaY*(event.deltaMode===1 ? 16 : event.deltaMode===2 ? frame.h : 1)
    move(at,at,Math.exp(clamp(-delta*.0025,-.7,.7)))
  },{passive:false})
  plot.ondblclick=event=>{if(view && inside(local(event))) fit()}

  plot.onpointerdown=event=>{
    const at=local(event)
    if(!view || event.button!==0 || !inside(at) || pointers.size>=2 || boxStart) return
    plot.setPointerCapture(event.pointerId)
    pointers.set(event.pointerId,at)
    if(event.shiftKey && pointers.size===1) boxStart=at
    else plot.classList.add('dragging')
    if(pointers.size===1 && !pending) inspect(nearest(at))
  }
  plot.onpointermove=event=>{
    if(!view) return
    const at=local(event)
    if(!pointers.has(event.pointerId)){
      if(!pending && !pointers.size && inside(at)){
        const index=nearest(at)
        if(index!==chosen && index>=0) inspect(index)
      }
      return
    }
    if(boxStart){
      byId('zoomBox')?.remove()
      svg('rect',{...selection(frame,boxStart,at),id:'zoomBox',fill:'#3954d620',stroke:'#3954d6','stroke-width':1})
      return
    }
    const from=gesture(pointers.values())
    pointers.set(event.pointerId,at)
    const to=gesture(pointers.values())
    if(from.x===to.x && from.y===to.y && from.distance===to.distance) return
    move(from,to,to.distance/from.distance)
  }
  plot.onpointerup=plot.onpointercancel=plot.onlostpointercapture=event=>{
    if(!pointers.delete(event.pointerId)) return
    if(!pointers.size) plot.classList.remove('dragging')
    if(!boxStart) return
    const box=selection(frame,boxStart,local(event))
    boxStart=null
    byId('zoomBox')?.remove()
    if(event.type!=='pointerup') return
    const next=boxRange(view,box)
    if(next && Math.min(next.dx,next.dy)>=minSpan) setRegion(next)
  }

  new ResizeObserver(()=>{
    if(points && (plot.clientWidth!==frame?.width || plot.clientHeight!==frame?.height)) layout()
  }).observe(plot)
  window.addEventListener('resize',layout)

  function display({real,imag,frequency_hz:freq}){
    const max=Math.max(...real.map(Math.abs),...imag.map(Math.abs))
    const factor=max>0 && max<1 ? 1000 : 1
    unit=factor===1?'Ω':'mΩ'
    const lo=freq && Math.min(...freq), hi=freq && Math.max(...freq)
    const gradient=lo>0 && hi>lo
    byId('frequencyKey').hidden=!gradient
    if(gradient){
      byId('lowFreq').textContent=hz(lo)
      byId('highFreq').textContent=hz(hi)
    }
    points=real.map((r,i)=>({
      x:r*factor, y:-imag[i]*factor, freq:freq?.[i],
      color:color(gradient ? (Math.log(freq[i])-Math.log(lo))/(Math.log(hi)-Math.log(lo)) : .35)
    }))
    const xs=points.map(p=>p.x), ys=points.map(p=>p.y)
    const x0=Math.min(...xs), x1=Math.max(...xs), y0=Math.min(...ys), y1=Math.max(...ys)
    const span=Math.max(x1-x0,y1-y0) || Math.max(1,Math.abs(x0),Math.abs(y0))
    bounds={dx:Math.max(x1-x0,span*.05)/.91,dy:Math.max(y1-y0,span*.05)/.91,
      cx:x0+(x1-x0)/2,cy:y0+(y1-y0)/2,equal:true}
    const scale=Math.max(bounds.dx,bounds.dy)
    minSpan=scale/100000
    maxSpan=scale*100
    if(!Number.isFinite(maxSpan) || minSpan===0){
      points=null
      throw Error('This spectrum is outside the displayable range.')
    }
    region=bounds
    axisForm.querySelectorAll('label span').forEach(label=>label.textContent=unit)
    status.textContent=points.length.toLocaleString()+' points'+(gradient?' · Color by frequency':'')
    byId('plotBody').hidden=byId('plotTools').hidden=false
    chosen=0
    layout()
  }

  detail.addEventListener('close',()=>{if(!detail.open) controller?.abort()})
  async function show(test,request){
    controller?.abort()
    points=view=frame=boxStart=null
    pointers.clear()
    plot.classList.remove('dragging')
    showAxes(false)
    if(detail.classList.contains('plotLarge')) expand(false)
    byId('scaleNotice').hidden=true
    panel.hidden=test.record_kind==='run_end' || !/\.mat$/i.test(test.data_filename)
    if(panel.hidden) return
    byId('plotBody').hidden=byId('plotTools').hidden=true
    status.textContent='Reading impedance data…'
    controller=new AbortController()
    const {signal}=controller
    try {
      const data=await request('/tests/'+test.pair_id+'/impedance',{signal})
      if(!signal.aborted) display(data)
    }catch(error){
      if(!signal.aborted) status.textContent=error.message || 'Spectrum unavailable'
    }
  }
  return {show}
})()
