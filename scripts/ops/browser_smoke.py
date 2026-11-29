"""Optional Playwright UI acceptance against a real instance; makes no business writes."""
import argparse
import json
from pathlib import Path
from playwright.sync_api import sync_playwright


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--url',required=True);parser.add_argument('--password-file',type=Path,required=True);parser.add_argument('--username',default='admin');parser.add_argument('--chromium',required=True);parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    errors=[]
    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(executable_path=args.chromium,headless=True,chromium_sandbox=True,args=['--no-proxy-server'])
        page=browser.new_page(viewport={'width':1440,'height':1000})
        page.on('pageerror',lambda error:errors.append(str(error)))
        page.goto(args.url,wait_until='domcontentloaded')
        page.wait_for_url('**/login')
        page.locator('[name=username]').fill(args.username)
        page.locator('[name=password]').fill(args.password_file.read_text().strip())
        page.locator('#loginForm button').click()
        page.wait_for_url(args.url.rstrip('/')+'/')
        page.locator('.project-card').first.wait_for(timeout=20000)
        initial=page.locator('#resultCount').inner_text()
        page.locator('#query').fill('服务器')
        page.locator('#searchForm').evaluate('form => form.requestSubmit()')
        page.locator('#projectResults .project-title').filter(has_text='服务器').first.wait_for(timeout=15000)
        page.screenshot(path=str(args.output.with_suffix('.png')),full_page=False)
        page.locator('[data-page=settings]').click()
        page.locator('#userList .account-row').first.wait_for(timeout=20000)
        page.locator('#sourceList .source-row').first.wait_for(timeout=20000)
        continuous=page.locator('#scheduleContinuous').is_checked()
        assert continuous,'Continuous collection must remain enabled'
        page.locator('#accountButton').click();page.locator('#accountDialog').wait_for(state='visible')
        page.locator('#closeAccount').click()
        page.locator('#logoutButton').click();page.wait_for_url('**/login')
        assert not errors,errors
        report={'login':True,'initial_results':initial,'search':True,'sources':True,'accounts':True,'continuous':continuous,'logout':True,'javascript_errors':errors}
        args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
        print(json.dumps(report,ensure_ascii=False))
        browser.close()

if __name__=='__main__':main()
