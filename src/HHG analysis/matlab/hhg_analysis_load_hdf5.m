function hhg_analysis_load_hdf5(fig,paths,mode,imageFrame)
%HHG_ANALYSIS_LOAD_HDF5 Attach current camera HDF5 without loading its stack.
% Frame mode is one fixed scan step. Explicit step_means mode keeps steps
% separate and represents each by the mean of all its recorded repetitions.
if nargin<3, mode='frames'; end
source=hhg_analysis_inspect_hdf5(paths,mode);
h=guidata(fig);
h.width=source.width; h.height=source.height;
if strcmp(mode,'frames')
    h.flength=source.frame_counts(1); h.delay=1:h.flength; axisLabel='Frame index (one scan step)';
else
    h.flength=numel(source.paths); h.delay=source.setpoints; axisLabel=source.parameter_name;
end
h.data=[]; h.nsel=1; h.loaded=2; h.filename=strjoin(source.paths,'; ');
h.x=(1:h.width)'; h.y=h.height:-1:1;
h.roi=0; h.roix=1; h.roiy=1; h.roiwidth=min(50,h.width); h.roiheight=min(50,h.height);
h.minval=0.1; h.maxval=1;
if nargin>=4
    assert(strcmp(mode,'frames')&&isscalar(imageFrame)&&imageFrame==fix(imageFrame)&&imageFrame>=1&&imageFrame<=h.flength, ...
        'HHG:Frame','Select a recorded frame within this file.');
    source.frame_offset=imageFrame-1; h.flength=1; h.delay=0; h.loaded=1;
end
background=workspace_background(h.width,h.height); h.bg=background.pixels;
% Validate the first candidate read under the actual correction policy before
% publishing any source, controls, ROI, calibration or cache changes.
candidate=figure('Visible','off','HandleVisibility','off');
cleanup=onCleanup(@()close(candidate));
guidata(candidate,h); setappdata(candidate,'hhg_hdf5_source',source);
setappdata(candidate,'hhg_apply_background',background.enabled);
setappdata(candidate,'hhg_background',background);
frame=hhg_analysis_read(candidate,1,1);
clear cleanup;
guidata(fig,h); setappdata(fig,'hhg_hdf5_source',source);
setappdata(fig,'hhg_apply_background',background.enabled);
setappdata(fig,'hhg_background',background);
hhg_analysis_reset_context(fig,axisLabel);
h.minval=double(min(frame,[],'all'))+31; h.maxval=double(max(frame,[],'all')); guidata(fig,h);
set(h.slider1,'Min',1,'Max',max(2,h.flength),'Value',1, ...
    'SliderStep',[1/max(1,h.flength) 1/max(1,h.flength)]);
if h.flength>1, set(h.slider1,'Enable','on'); else, set(h.slider1,'Enable','off'); end
set([h.pushbutton2 h.pushbutton3 h.radiobutton1 h.radiobutton2],'Enable','on');
set(h.pushbutton15,'String','Export data to workspace');
[~,name,extension]=fileparts(source.paths{1});
if strcmp(mode,'frames'), label=[name extension]; else, label=sprintf('%d HDF5 scan steps',h.flength); end
set(h.text2,'String',label,'TooltipString',h.filename);
set(h.text15,'String','HDF5 v2.0','TooltipString','Raw pixels stay on disk; completed schema-2.0 input, read in bounded batches.');
hhg_analysis_trace(fig);
end

function background=workspace_background(width,height)
% The original ShowScanGUI loaders: take 0.95*bg from the base workspace at
% load time (0 when bg is absent). It applies to this load only; later
% Use/Discard background changes the workspace bg for the next load.
pixels=0;
if evalin('base','exist(''bg'',''var'')')
    try
        pixels=evalin('base','bg')*0.95;
    catch e
        fprintf('Workspace bg ignored (%s).\n',e.message); pixels=0;
    end
end
enabled=~all(pixels(:)==0);
if enabled
    assert(isnumeric(pixels)&&(isscalar(pixels)||isequal(size(pixels),[width height])), 'HHG:Background', ...
        'Workspace bg is %s but the data are %dx%d [x,y]. Press Discard background or make a matching bg.', ...
        mat2str(size(pixels)),width,height);
    disp('Loaded background data (name: bg) from workspace.');
else
    disp('No background data (name: bg) in workspace.');
end
% Provenance identifies which bg was subtracted (pixels themselves are not
% copied into exported processing records).
values=double(pixels(:));
background=struct('pixels',pixels,'enabled',enabled,'source','workspace variable bg at load', ...
    'scale',0.95,'class',class(pixels),'size',size(pixels), ...
    'scaled_min',min(values),'scaled_max',max(values),'scaled_mean',mean(values));
end
