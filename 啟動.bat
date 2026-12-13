@echo off
cd /d "%~dp0"
if not exist ".installed-v2" (
  echo First run: installing packages, please wait...
  python -m pip install -r requirements.txt || goto :err
  python -m playwright install chromium || goto :err
  echo ok> .installed-v2
)
python app.py
pause
goto :eof
:err
echo Install failed. Please install Python 3.9+ and tick "Add Python to PATH".
pause
