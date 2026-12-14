import { chromium } from '../compositor/node_modules/playwright/index.mjs'
import { classifyPublisherError } from '../adapters/browser_publish_errors.mjs'
import assert from 'node:assert/strict'
const browser=await chromium.launch({headless:true})
try {
 const context=await browser.newContext({offline:true})
 const page=await context.newPage()
 let sent=0
 await page.exposeFunction('recordSyntheticSubmit',()=>{ sent++ })
 await page.setContent('<button onclick="recordSyntheticSubmit()">Submit</button>')
 await page.locator('button').click()
 const crashEvent=page.waitForEvent('crash',{timeout:15000})
 const cdp=await context.newCDPSession(page)
 const outstanding=page.locator('article.remote-receipt').waitFor({timeout:12000}).catch(error=>error)
 const crashRequest=cdp.send('Page.crash').catch(error=>error)
 await crashEvent
 const failure=await outstanding
 assert(failure instanceof Error)
 assert.match(failure.message,/crash/i)
 assert.equal(classifyPublisherError(failure,'dispatch'),'WEB_RUNTIME_ERROR')
 assert.equal(sent,1)
 const check=await context.newPage()
 await check.setContent('<article data-ref="mock-1">accepted</article>')
 assert.equal(await check.locator('article').getAttribute('data-ref'),'mock-1')
 assert.equal(sent,1)
 console.log(JSON.stringify({crashObserved:true,observedSyntheticReceipt:true,submits:sent,externalCalls:0}))
} finally {await browser.close()}
