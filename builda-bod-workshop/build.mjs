import {readFileSync,writeFileSync} from 'node:fs'
const wasm=readFileSync('target/wasm32-unknown-unknown/release/builda_bod_workshop.wasm').toString('base64')
const html=readFileSync('preview.html','utf8').replace('WASM_DATA',wasm).replace('<!--LOGIC-->',()=>readFileSync('log.js','utf8'))
writeFileSync('builda-bod-workshop.html',html)
