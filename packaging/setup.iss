#define AppName "SPD DC Calculator"
#define Binary "SPD DC Calculator.exe"
[Setup]
AppId={{833AB6D7-26D9-42DA-9ABB-298A3BD67837}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher=yunhyok
AppPublisherURL=https://github.com/yunhyok/spd-dc-calculator
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableDirPage=no
DisableProgramGroupPage=yes
AllowNoIcons=yes
PrivilegesRequired=admin
PrivilegesRequiredOverridesAllowed=commandline
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist\installer
OutputBaseFilename=SPD-DC-Calculator-Setup-{#AppVersion}-x64
SetupIconFile=..\build\calculator.ico
UninstallDisplayIcon={app}\{#Binary}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
; The only per-user area this script names is the folder of fetched libraries that uninstalling removes.
UsedUserAreasWarning=no

[Languages]
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\dist\SPD DC Calculator\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\build\notices\*"; DestDir: "{app}\notices"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "notices\*"; DestDir: "{app}\notices"; Flags: ignoreversion recursesubdirs
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#Binary}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#Binary}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#Binary}"; Description: "{cm:LaunchProgram,{#StringChange(AppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; The NVIDIA libraries that the application fetched for the user who uninstalls it (about 1.2 GB).
; The settings beside them stay, as do the libraries of other users of the computer.
Type: filesandordirs; Name: "{localappdata}\{#AppName}\gpu"
