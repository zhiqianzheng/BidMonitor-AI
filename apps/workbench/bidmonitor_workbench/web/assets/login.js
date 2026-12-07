'use strict';
document.querySelector('#loginForm').addEventListener('submit',async event => {
  event.preventDefault();
  const form=event.currentTarget, button=form.querySelector('button'), error=document.querySelector('#loginError');
  button.disabled=true; error.textContent='';
  try {
    const response=await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.fromEntries(new FormData(form))),signal:AbortSignal.timeout(15000)});
    const data=await response.json();
    if (!response.ok) throw new Error(data.detail || '暂时无法登录');
    form.reset();
    const destination = /^#(?:project\/[A-Za-z0-9_-]{1,128}|settings\/alerts|alerts|subscriptions|favorites)$/.test(location.hash) ? location.hash : '';
    location.replace('/' + destination);
  } catch (e) { error.textContent=e.message || '连接失败，请重试'; }
  finally { button.disabled=false; }
});
