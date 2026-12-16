; Inno Setup 6 installer script for Audiobook Toolkit (Windows x64)
; Builds a single self-contained installer: Audiobook Toolkit Setup.exe
; Installs per-user (no Admin/UAC prompt required) with Start Menu & Desktop shortcuts.

#ifndef SourceDistDir
  #define SourceDistDir "..\.build\win_dist\Audiobook Toolkit"
#endif
#ifndef IconFile
  #define IconFile "..\.build\AppIcon.ico"
#endif
#ifndef OutputDir
  #define OutputDir ".."
#endif
#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

[Setup]
AppId={{8C7E2C5E-3F4B-4D1B-9A2D-7F1D8E9B4C12}
AppName=Audiobook Toolkit
AppVersion={#AppVersion}
AppPublisher=Audiobook Toolkit
DefaultDirName={localappdata}\Audiobook Toolkit
DefaultGroupName=Audiobook Toolkit
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename=Audiobook Toolkit Setup
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\Audiobook Toolkit.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &Desktop shortcut"; GroupDescription: "Additional shortcuts:"

[Files]
Source: "{#SourceDistDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Audiobook Toolkit"; Filename: "{app}\Audiobook Toolkit.exe"; IconFilename: "{app}\Audiobook Toolkit.exe"
Name: "{autoprograms}\Audiobook Toolkit Read Me"; Filename: "{app}\READ ME FIRST.txt"
Name: "{autodesktop}\Audiobook Toolkit"; Filename: "{app}\Audiobook Toolkit.exe"; IconFilename: "{app}\Audiobook Toolkit.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\Audiobook Toolkit.exe"; Description: "Launch Audiobook Toolkit"; Flags: nowait postinstall skipifsilent
Filename: "{app}\Audiobook Toolkit.exe"; Flags: nowait skipifnotsilent
