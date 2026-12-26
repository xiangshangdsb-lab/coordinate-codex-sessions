// Offline reference for synthetic prompt/schema pairs from measure_inline.py.
// No model-specific framing, cache discounts or network downloads.
'use strict'
const fs = require('node:fs')
const crypto = require('node:crypto')
const data = fs.readFileSync(process.argv[2])
if (crypto.createHash('sha256').update(data).digest('hex')!='446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d') throw Error('Unexpected o200k_base ranks digest')
const ranks = new Map()
for (let line of data.toString().trim().split('\n')) {
  let [k,n] = line.split(' ')
  ranks.set(Buffer.from(k,'base64').toString('latin1'), Number(n))
}
const pattern = /[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]*[\p{Ll}\p{Lm}\p{Lo}\p{M}]+(?:'[sStTmMdD]|'[rR][eE]|'[vV][eE]|'[lL][lL])?|[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]+[\p{Ll}\p{Lm}\p{Lo}\p{M}]*(?:'[sStTmMdD]|'[rR][eE]|'[vV][eE]|'[lL][lL])?|\p{N}{1,3}| ?[^\s\p{L}\p{N}]+[\r\n/]*|\s*[\r\n]+|\s+(?!\S)|\s+/gu
const memo = new Map()
function piece(str) {
  if (memo.has(str)) return memo.get(str)
  const word = Buffer.from(str).toString('latin1')
  if (ranks.has(word)) {memo.set(str, 1); return 1}
  const parts = word.split('')
  for (;;) {
    let idx = -1, rank = 1e9
    for(let i = 0; i+1<parts.length;i++) {
      const n = ranks.get(parts[i]+parts[i+1])
      if (n<rank) {idx=i; rank=n}
    }
    if(idx === -1) break
    parts.splice(idx,2,parts[idx]+parts[idx+1])
  }
  memo.set(str, parts.length)
  return parts.length
}
function count(text) {
  const items = text.match(pattern) || []
  if(items.join('')!==text)throw Error('mismatch')
  return items.reduce((a,v)=>a+piece(v),0)
}
const pairs = JSON.parse(fs.readFileSync(0, 'utf8'))
let prompt = 0
let schema = 0
for (const [p, s] of pairs) {
  prompt += count(p)
  schema += count(s)
}
console.log(JSON.stringify({prompt, schema, total: prompt + schema}))
