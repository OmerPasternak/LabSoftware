function hhg_exit_when_unused(action,hostPid)
%HHG_EXIT_WHEN_UNUSED Stop the hidden analysis server once its windows are gone.
%   hhg_exit_when_unused('start',hostPid) is called only by
%   launch_matlab_hidden.ps1, inside the dedicated invisible COM server that
%   script created. That script normally quits the server as soon as the last
%   figure closes. If the script itself was killed (Task Manager, logoff, a test
%   timeout), nothing would quit the server and an invisible MATLAB would stay
%   in memory for good; on 2026-12-08, 61 of them held about 25 GB of RAM.
%
%   This timer is the backup. It checks every 5 s and, once a window has been
%   open and then no figure has been open for six checks in a row (about 30 s),
%   it stops the server. If no window ever appears it stops the server after
%   10 min (startup took 82 s on a heavily loaded PC).
%
%   hostPid is the "MATLAB.exe /MLAutomation -Embedding" host process that owns
%   this MATLAB (R2026b runs the COM server as two processes). quit alone leaves
%   that host running once its COM client is gone, so the host's process tree is
%   stopped too, but only while it is still the same process (same start time)
%   as when this timer started. Pass [] to only quit. Never call this function
%   in an interactive MATLAB session.
if nargin<1 || ~strcmp(action,'start')
    error('HHG:ExitWhenUnused','Only hhg_exit_when_unused(''start'',hostPid) is supported.');
end
if nargin<2, hostPid=[]; end
hostStart=processStartTicks(hostPid);
if isempty(hostStart), hostPid=[]; end
old=timerfind('Name','hhg_exit_when_unused');
if ~isempty(old), stop(old); delete(old); end
checks=0;
idleChecks=0;
seenFigure=false;
watch=timer('Name','hhg_exit_when_unused','StartDelay',5,'Period',5, ...
    'ExecutionMode','fixedSpacing','BusyMode','drop','TimerFcn',@check);
start(watch);

    function check(~,~)
        checks=checks+1;
        if isempty(findall(groot,'Type','figure'))
            idleChecks=idleChecks+1;
        else
            seenFigure=true;
            idleChecks=0;
        end
        if (seenFigure && idleChecks>=6) || (~seenFigure && checks>=120)
            stopServer();
        end
    end

    function stopServer()
        if ~isempty(hostPid) && isequal(processStartTicks(hostPid),hostStart)
            % Stops the host and, with /T, this MATLAB under it.
            system(sprintf('taskkill /PID %d /T /F',hostPid));
        end
        quit('force');
    end
end

function ticks=processStartTicks(pid)
% Start time of a MATLAB.exe process, or [] if pid is not a running MATLAB.exe.
ticks=[];
if isempty(pid), return; end
try
    process=System.Diagnostics.Process.GetProcessById(double(pid));
    if strcmpi(char(process.ProcessName),'MATLAB')
        ticks=process.StartTime.Ticks;
    end
catch
    ticks=[];
end
end
