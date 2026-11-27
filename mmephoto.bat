@echo off
cd /d "%~dp0"
chcp 65001 >nul

:: Read first argument
set CMD=%1

if "%CMD%"=="" goto menu
if "%CMD%"=="install" goto install
if "%CMD%"=="update" goto update
if "%CMD%"=="reset" goto reset
if "%CMD%"=="start" goto start
if "%CMD%"=="stop" goto stop
if "%CMD%"=="setup" goto setup
if "%CMD%"=="restart" goto restart
if "%CMD%"=="status" goto status
if "%CMD%"=="add_to_path" goto add_to_path
if "%CMD%"=="6" goto add_to_path
if "%CMD%"=="help" goto help

echo [!] Lenh khong hop le! Go "mmephoto help" de xem cac lenh.
goto end

:menu
echo ========================================================
echo       LL PHOTOBOOTH - MMEPHOTO MANAGEMENT SCRIPT
echo ========================================================
echo  1. Cai dat (Install) - Tao Startup chay ngam cung Win
echo  2. Cap nhat (Update) - Tai code moi nhat va Restart
echo  3. Reset cau hinh    - Xoa phong cu va Dang ky lai
echo  4. Start             - Bat script chay ngam
echo  5. Stop              - Tat script dang chay ngam
echo  6. Khoi dong lai      - Tat roi bat lai dong bo (khi bi treo)
echo  7. Trang thai        - Xem tool co dang chay, hang cho, loi gan nhat
echo ========================================================
set /p opt="Chon tuy chon (1-7): "
if "%opt%"=="1" goto install
if "%opt%"=="2" goto update
if "%opt%"=="3" goto reset
if "%opt%"=="4" goto start
if "%opt%"=="5" goto stop
if "%opt%"=="6" goto restart
if "%opt%"=="7" goto status
goto end

:help
echo Cac lenh ho tro:
echo   mmephoto install  - Cai dat thu vien, tao shortcut Startup
echo   mmephoto update   - Tai code moi nhat tu Github va tu dong Restart
echo   mmephoto setup    - Mo Terminal de nhap thong tin Phong
echo   mmephoto reset    - Xoa file config.json de dang ky lai phong
echo   mmephoto start    - Chay ngam sync_client.py
echo   mmephoto stop     - Dung sync_client.py
echo   mmephoto restart  - Khoi dong lai dong bo (khi bi treo) va xem trang thai
echo   mmephoto status   - Xem trang thai dong bo va 20 dong log cuoi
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
echo      Neu lan dau, hay chay file "sync_client.py" de dien Thong tin chi nhanh.
if "%CMD%"=="" pause
goto end

:update
echo [*] Dang dung sync_client.py de update...
call :kill_sync
echo [*] Dang tai code moi nhat tu Github (khong can Git) va khoi dong lai...
:: Cung 1 dong: file .bat nay co the bi thay trong luc cap nhat, cmd khong duoc doc tiep file cu
cmd /c "python sync_client.py --update & call mmephoto.bat start" & exit /b 0

:reset
echo [*] Dang dung service...
call :kill_sync

echo [*] Dang xoa cau hinh cu...
if exist config.json del config.json

echo [OK] Đã xóa config! Mo giao dien de ban dang ky lai phong...
start cmd /k "python sync_client.py"
goto end

:start
echo [*] Dang chay ngam sync_client.py...
if exist run_hidden.vbs (
    start wscript.exe run_hidden.vbs
    echo [OK] Da bat!
) else (
    echo [!] Vui long chay chuc nang Cai dat (Install) truoc!
)
if "%CMD%"=="" pause
goto end

:stop
echo [*] Dang tat ngam sync_client.py...
call :kill_sync
echo [OK] Da tat!
if "%CMD%"=="" pause
goto end

:restart
echo [*] Dang khoi dong lai dong bo anh...
call :kill_sync
if exist run_hidden.vbs (
    start "" wscript.exe run_hidden.vbs
) else (
    start "" /min cmd /c python sync_client.py
)
echo [*] Cho 20 giay de tool khoi dong (va tu cap nhat neu co ban moi)...
:: Cung 1 dong: tool co the tu cap nhat file .bat nay trong luc dang cho
timeout /t 20 /nobreak >nul & python sync_client.py --status & echo. & echo Dong "Tinh trang" ghi DANG CHAY la da xong. Neu ghi KHONG CHAY: chup man hinh nay gui quan ly. & echo Nhan phim bat ky de dong cua so nay. & pause >nul & exit /b 0

:status
python sync_client.py --status
if "%CMD%"=="" pause
goto end

:setup
echo [*] Dang mo giao dien de Dang ky Thong tin Phong...
start cmd /k "python sync_client.py"
goto end

:end
exit /b 0

:: Tắt mọi tiến trình sync_client.py / run_hidden.vbs đang chạy.
:: Dùng PowerShell (Get-CimInstance) thay cho wmic: wmic đã bị gỡ trên Windows 11 24H2 nên lệnh cũ
:: thất bại mà không báo gì -> bản cũ vẫn chạy, bản mới tự thoát vì khoá 1 tiến trình -> update không có tác dụng.
:kill_sync
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process | Where-Object { ($_.Name -match '^(python|pythonw|wscript)\.exe$') -and ($_.CommandLine -match 'sync_client\.py|run_hidden\.vbs') } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1
:: Chờ tiến trình cũ nhả khoá (cổng 49512) trước khi bật lại
timeout /t 2 /nobreak >nul 2>&1
exit /b 0
