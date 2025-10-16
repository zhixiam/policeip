#用來啟動test的命令
#python -m scripts.test_police_db
#python -m scripts.test_cgnat_conn

正常狀態
=== 全庫健康檢查 ===
bcc:best     -> OK (76ms)
bcc:cctv     -> OK (71ms)
bcc:cy       -> OK (53ms)
bcc:nty      -> OK (82ms)
bcc:sh       -> OK (67ms)
cgnat:core   -> OK (54ms)
isc:best     -> OK (73ms)
isc:cctv     -> OK (37ms)
isc:cy       -> OK (42ms)
isc:nty      -> OK (73ms)
isc:sh       -> OK (59ms)

警政查詢流程
cgnat → private_addr → ISC → remote_id/mac
      → not_private_addr → BCC → remote_id/mac

匯出環境
pip freeze > requirements.txt
安裝環境(需要建虛擬環境)
pip install -r requirements.txt 

背景執行

Windows
pythonw app.py

Linux
方法1
在終端機後面加 &
python app.py &
這樣程式就會在背景執行，但當你登出後就會中斷。

方法2 
使用 nohup
nohup python app.py > output.log 2>&1 &

說明:
nohup：忽略 hangup 信號，登出後仍然會繼續跑
> output.log 2>&1：把標準輸出和錯誤輸出寫到檔案
&：放到背景