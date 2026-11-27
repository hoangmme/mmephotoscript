@echo off
cd /d "%~dp0"
chcp 65001 >nul

:: Bam dup file nay (hoac bieu tuong "Dong bo anh LL" tren man hinh) = mo bang dieu khien.
:: Giao dien nam trong sync_client.py (--menu): co mau, lam xong quay lai menu, khong tu dong.
set CMD=%1

if "%CMD%"=="" goto menu
if "%CMD%"=="menu" goto menu
if "%CMD%"=="install" goto install
if "%CMD%"=="update" goto update
if "%CMD%"=="reset" goto reset
if "%CMD%"=="start" goto start
if "%CMD%"=="stop" goto stop
if "%CMD%"=="setup" goto setup
if "%CMD%"=="restart" goto restart
if "%CMD%"=="status" goto status
if "%CMD%"=="add_to_path" goto add_to_path
if "%CMD%"=="help" goto help

echo [!] Lenh khong hop le! Go "mmephoto help" de xem cac lenh.
goto end

:menu
:: Cung 1 dong: chon "Cap nhat" trong menu co the thay file .bat nay; ma 10 = mo lai menu bang code moi
python sync_client.py --menu & (if errorlevel 10 goto menu) & exit /b 0

:help
echo Cac lenh ho tro:
echo   mmephoto          - Mo bang dieu khien (trang thai co mau, bat/tat, khoi dong lai, cap nhat)
echo   mmephoto status   - Xem trang thai dong bo va log gan nhat
echo   mmephoto restart  - Khoi dong lai dong bo (khi bi treo) va xem trang thai
echo   mmephoto start    - Bat dong bo chay ngam (kiem tra da chay that)
echo   mmephoto stop     - Tat dong bo
echo   mmephoto update   - Tai code moi nhat tu Github va tu dong bat lai
echo   mmephoto install  - Cai thu vien, tao Startup chay cung Windows
echo   mmephoto setup    - Mo cua so nhap thong tin Phong
echo   mmephoto reset    - Xoa config.json de dang ky lai phong
goto end

:install
echo [*] Dang cai dat thu vien Python (requirements.txt)...
if exist requirements.txt (
    python -m pip install -r requirements.txt
) else (
    python -m pip install requests watchdog pillow
)

echo [*] Tao script vbs de chay ngam...
echo Set oShell = CreateObject ("Wscript.Shell") > run_hidden.vbs
echo Dim strArgs >> run_hidden.vbs
echo strArgs = "cmd /c python sync_client.py" >> run_hidden.vbs
echo oShell.Run strArgs, 0, false >> run_hidden.vbs

echo [*] Them vao Startup (Khoi dong cung Windows)...
set STARTUP_DIR=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup
set SHORTCUT_PATH=%STARTUP_DIR%\LL_Photobooth_Sync.lnk
set VBS_PATH=%CD%\run_hidden.vbs
powershell -Command "$wshell = New-Object -ComObject WScript.Shell; $shortcut = $wshell.CreateShortcut('%SHORTCUT_PATH%'); $shortcut.TargetPath = 'wscript.exe'; $shortcut.Arguments = '\"%VBS_PATH%\"'; $shortcut.WorkingDirectory = '%CD%'; $shortcut.Save()"

echo.
echo [OK] DA CAI DAT XONG!
echo      Neu lan dau, hay chay "mmephoto setup" de dien thong tin chi nhanh.
goto end

:update
echo [*] Dang tat dong bo de cap nhat...
call :kill_sync
echo [*] Dang tai code moi nhat tu Github (khong can Git) va bat lai...
:: Cung 1 dong: file .bat nay co the bi thay trong luc cap nhat, cmd khong duoc doc tiep file cu
python sync_client.py --update & python sync_client.py --start & exit /b 0

:reset
echo [*] Dang tat dong bo...
call :kill_sync
echo [*] Dang xoa cau hinh cu...
if exist config.json del config.json
echo [OK] Da xoa config! Mo cua so de dang ky lai phong...
start "Dang ky phong" cmd /k "python sync_client.py"
goto end

:start
python sync_client.py --start
goto end

:stop
python sync_client.py --stop
goto end

:restart
:: Cung 1 dong: tool co the tu cap nhat file .bat nay trong luc khoi dong
python sync_client.py --restart --pause & exit /b 0

:status
python sync_client.py --status
goto end

:setup
echo [*] Dang mo cua so de Dang ky Thong tin Phong...
start "Dang ky phong" cmd /k "python sync_client.py"
goto end

:add_to_path
powershell -NoProfile -Command "$p=[Environment]::GetEnvironmentVariable('PATH','User'); if($p -notlike '*%~dp0*'){[Environment]::SetEnvironmentVariable('PATH', $p + ';%~dp0', 'User')}"
echo [OK] Da them thu muc tool vao PATH (mo lai cmd de dung lenh mmephoto).
goto end

:end
exit /b 0

:: Tat moi tien trinh dong bo (ca ban cu chay qua run_hidden.vbs), TRU bang dieu khien / lenh xem trang thai.
:: Dung PowerShell (Get-CimInstance) thay cho wmic: wmic da bi go tren Windows 11 24H2.
:kill_sync
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process | Where-Object { ($_.Name -match '^(python|pythonw|wscript)\.exe$') -and ($_.CommandLine -match 'sync_client\.py|run_hidden\.vbs') -and ($_.CommandLine -notmatch '--(menu|status|update|restart|stop|start)') } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1
:: Cho tien trinh cu nha khoa (cong 49512) truoc khi bat lai
timeout /t 2 /nobreak >nul 2>&1
exit /b 0
