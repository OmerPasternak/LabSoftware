function hhg_analysis_current_action(fig,control,event) %#ok<INUSD>
%HHG_ANALYSIS_CURRENT_ACTION Use current HDF5 adapters for original controls.
h=guidata(fig); tag=get(control,'Tag');
switch tag
    case 'slider1'
        h.nsel=round(get(control,'Value')); guidata(fig,h); hhg_analysis_render(fig);
    case {'radiobutton1','radiobutton2'}
        h.scale=strcmp(tag,'radiobutton2');
        set(h.radiobutton1,'Value',~h.scale); set(h.radiobutton2,'Value',h.scale);
        guidata(fig,h); hhg_analysis_render(fig);
    case 'pushbutton3'
        h.roi=0; guidata(fig,h);
        if isappdata(fig,'hhg_trace'), rmappdata(fig,'hhg_trace'); end
        hhg_analysis_render(fig);
    case 'pushbutton14'
        [f,p]=uiputfile('*.png','Export current analysis figure');
        if ~isequal(f,0), assert(~isfile(fullfile(p,f)),'HHG:Exists','Choose a new output filename.'); exportapp(fig,fullfile(p,f)); hhg_analysis_write_processing(fullfile(p,f),hhg_analysis_processing(fig)); end
    case 'pushbutton15'
        hhg_analysis_export_workspace(fig);
    case 'pushbutton19'
        % Original Use as background: the image as loaded (already corrected if
        % a bg was applied, as in the original) becomes workspace bg; the next
        % load subtracts 0.95*bg.
        assignin('base','bg',hhg_analysis_read(fig,h.nsel,1));
    case 'pushbutton20'
        % Original Discard background: bg=0, so the next load subtracts nothing.
        assignin('base','bg',0);
    case 'pushbutton17'
        hhg_analysis_current_fourier(fig,'full');
    case 'pushbutton23'
        hhg_analysis_select_roi(fig); hhg_analysis_current_fourier(fig,'selected');
    case 'pushbutton24'
        assert(h.width>=966&&h.height>=118,'HHG:ROI','The source fixed ROI [374 77 593 42] does not fit this acquisition geometry. Select an explicit ROI instead.');
        hhg_analysis_select_roi(fig,[374 77 593 42]); hhg_analysis_current_fourier(fig,'selected');
    case {'pushbutton21','pushbutton25','pushbutton26','pushbutton27'}
        hhg_analysis_current_masks(fig,tag);
    case 'checkbox1'
        if get(control,'Value'), zoom(fig,'on'); else, zoom(fig,'off'); end
    case 'checkbox2'
        if get(control,'Value'), datacursormode(fig,'on'); else, datacursormode(fig,'off'); end
    otherwise
        error('HHG:Action','No current-format adapter for %s.',tag);
end
end
