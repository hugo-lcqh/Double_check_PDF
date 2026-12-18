; Inno Setup 6 installer script for Double Check PDF (Windows x64, per-user).
;
; Builds a single self-contained installer (`DoubleCheckPDF-Setup.exe`) from the
; PyInstaller `--onedir` bundle (`dist\DoubleCheckPDF\`), including:
;   - DoubleCheckPDF.exe (GUI desktop launcher, console=False)
;   - pdfcheck.exe       (CLI binary, console=True)
;   - _internal\         (shared Python/FastAPI/PyMuPDF runtime & Web UI assets)
;   - tesseract\         (bundled Tesseract OCR engine, vie+eng tessdata & licenses)
;
; Compile via:
;   ISCC.exe packaging\windows\installer.iss

#ifndef MyAppName
  #define MyAppName "Double Check PDF"
#endif
#ifndef MyAppVersion
  #define MyAppVersion "0.4.0-beta.1"
#endif
#ifndef MyAppVersionNumeric
  #define MyAppVersionNumeric "0.4.0.0"
#endif
#ifndef MyAppPublisher
  #define MyAppPublisher "Double Check PDF"
#endif
#ifndef MyAppExeName
  #define MyAppExeName "DoubleCheckPDF.exe"
#endif
#ifndef MyCliExeName
  #define MyCliExeName "pdfcheck.exe"
#endif
#ifndef MyDistDir
  #define MyDistDir "..\..\dist\DoubleCheckPDF"
#endif
#ifndef MyOutputDir
  #define MyOutputDir "..\..\dist\release"
#endif
#ifndef MyIconFile
  #define MyIconFile "..\..\build\windows\double_check_pdf.ico"
#endif

[Setup]
; Fixed GUID uniquely identifying Double Check PDF across upgrades/uninstalls.
AppId={{7B6F8C4E-3A19-4E5D-9C2B-6F41E8A2D501}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\DoubleCheckPDF
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
; Per-user install into %LOCALAPPDATA%\Programs\DoubleCheckPDF (no Admin UAC prompt).
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; Detect running DoubleCheckPDF.exe via Win32 mutex for safe upgrade/uninstall.
AppMutex=Local\DoubleCheckPDFAppMutex
CloseApplications=yes
CloseApplicationsFilter=*.exe
RestartApplications=no
OutputDir={#MyOutputDir}
OutputBaseFilename=DoubleCheckPDF-Setup
SetupIconFile={#MyIconFile}
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
DisableWelcomePage=no
VersionInfoVersion={#MyAppVersionNumeric}
VersionInfoProductName={#MyAppName}
VersionInfoDescription=100% Local PDF Contract Diff & Risk Checker

[Languages]
; Built-in Inno Setup 6 English messages file (guaranteed available without external .isl packs).
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
; Desktop shortcut checked by default; users may uncheck during interactive setup.
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
; Required PE entrypoints (ISCC fails the build if either executable is missing).
Source: "{#MyDistDir}\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#MyDistDir}\{#MyCliExeName}"; DestDir: "{app}"; Flags: ignoreversion
; Shared PyInstaller --onedir runtime & offline Web UI static assets.
Source: "{#MyDistDir}\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs
; Bundled Tesseract OCR runtime, Vietnamese + English tessdata, configs, and license notices.
Source: "{#MyDistDir}\tesseract\tesseract.exe"; DestDir: "{app}\tesseract"; Flags: ignoreversion
Source: "{#MyDistDir}\tesseract\tessdata\vie.traineddata"; DestDir: "{app}\tesseract\tessdata"; Flags: ignoreversion
Source: "{#MyDistDir}\tesseract\tessdata\eng.traineddata"; DestDir: "{app}\tesseract\tessdata"; Flags: ignoreversion
Source: "{#MyDistDir}\tesseract\*"; DestDir: "{app}\tesseract"; Excludes: "tesseract.exe,tessdata\vie.traineddata,tessdata\eng.traineddata"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\{#MyAppExeName}"; Comment: "100% Local PDF Contract Diff & Risk Checker"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\{#MyAppExeName}"; Comment: "100% Local PDF Contract Diff & Risk Checker"; Tasks: desktopicon

[Run]
; Optional launch after interactive install; automatically skipped under /VERYSILENT / /SILENT.
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent
