function records(){return sets.filter(s=>s.lift===$('lift').value)}
function render(){
 const rows=records(),daily=new Map()
 for(const s of rows)daily.set(s.day,Math.max(s.lb,daily.get(s.day)||0))
 const points=[...daily].slice(-30),n=points.length
 const graph=$('graph')
 graph.style.display=n?'block':'none'
 $('copy').hidden=true
 $('share').disabled=!n
 $('history').replaceChildren()
 if(!n){$('trend').textContent='Log a set to start tracking your daily best for this lift.';return}
 const delta=points.at(-1)[1]-points[0][1]
 $('trend').textContent='Daily best · '+(n===1?'1 day':(delta>=0?'+':'')+delta+' lb over '+n+' training days')
 const values=points.map(p=>p[1]),min=Math.min(...values),max=Math.max(...values)
 const xy=values.map((w,i)=>[n===1?170:32+i*276/(n-1),max===min?54:85-60*(w-min)/(max-min)])
 const line=xy.map(p=>p.join(',')).join(' ')
 const labels=[...new Set([0,n-1])].map(i=>{
   const [x,y]=xy[i]
   return '<text x="'+x+'" y="'+(y-10)+'">'+values[i]+' lb</text><text x="'+x+'" y="114">'+points[i][0].slice(5).replace('-','/')+'</text>'
 }).join('')
 graph.innerHTML='<g stroke="var(--line)"><path d="M0 25H340M0 55H340M0 85H340"/></g><polyline fill="none" stroke="var(--accent)" stroke-width="3" points="'+line+'"/>'+xy.map(([x,y])=>'<circle cx="'+x+'" cy="'+y+'" r="4" fill="var(--accent)"/>').join('')+'<g text-anchor="middle" font-size="12" fill="currentColor">'+labels+'</g>'
 for(const s of rows.slice(-10).reverse()){
  const row=document.createElement('div'),del=document.createElement('button')
  row.className='row entry'
  row.textContent=s.day.slice(5).replace('-','/')+'　'+s.lb+' lb × '+s.reps
  del.textContent='Remove'
  del.onclick=()=>{if(confirm('Remove this set?')){sets.splice(sets.indexOf(s),1);save();render()}}
  row.append(del);$('history').append(row)
 }
}
$('lift').onchange=render
$('log').onclick=()=>{
 const reps=Number($('reps').value)
 if(!Number.isInteger(reps)||reps<1||reps>999){$('notice').textContent='Enter 1–999 reps.';return}
 const now=new Date(),day=new Date(now-now.getTimezoneOffset()*60000).toISOString().slice(0,10)
 sets.push({day,lift:$('lift').value,lb:Number($('weight').value),reps})
 $('notice').textContent='Set logged · '+$('lift').value
 save();render()
}
$('share').onclick=async()=>{
 const rows=records(),day=rows.at(-1).day
 const text=['builda-bod-workshop • '+$('lift').value+' • '+day,...rows.filter(s=>s.day===day).map(s=>s.lb+' lb × '+s.reps),$('trend').textContent].join('\n')
 try{
  if(navigator.share)await navigator.share({text})
  else{await navigator.clipboard.writeText(text);$('notice').textContent='Summary copied.'}
 }catch(e){if(e.name!=='AbortError'){$('copy').hidden=false;$('copy').value=text;$('copy').select()}}
}
render()
