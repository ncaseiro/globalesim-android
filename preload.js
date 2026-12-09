// Runs before office.php: lets the page ask the desktop app to bring the window forward on an incoming call.
const { contextBridge, ipcRenderer, webFrame } = require('electron');
contextBridge.exposeInMainWorld('gsDesktop', { incoming: (t) => ipcRenderer.send('gs-incoming', String(t || '')), app: 'windows', version: '1.0.0' });
// office.php shows a "Incoming call" / "Call for <dept>" notification when the window is hidden: hook it
webFrame.executeJavaScript(`(function(){var N=window.Notification;if(!N||N.__gs)return;
function W(t,o){try{if(/call/i.test(String(t)))window.gsDesktop.incoming(t)}catch(e){}return new N(t,o)}
W.prototype=N.prototype;Object.defineProperty(W,'permission',{get:function(){return N.permission}});
W.requestPermission=function(){return N.requestPermission.apply(N,arguments)};W.__gs=1;window.Notification=W;})();`);
