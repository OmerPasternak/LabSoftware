function data = hhg_analysis_read(fig,first,count)
%HHG_ANALYSIS_READ Bounded raw-frame access in MATLAB [x,y,frame] order.
% Current schema-2.0 HDF5 is read by hyperslab; legacy arrays stay supported.
h=guidata(fig);
assert(first>=1&&count>=1&&first+count-1<=h.flength,'HHG:Frames','Requested frame range is outside the source.');
if isappdata(fig,'hhg_hdf5_source')
    source=getappdata(fig,'hhg_hdf5_source');
    if strcmp(source.mode,'frames')
        offset=0; if isfield(source,'frame_offset'), offset=source.frame_offset; end
        data=h5read(source.paths{1},'/images',[1 1 first+offset],[h.width h.height count]);
    else
        % One derived sample per scan step, never one artificial delay per
        % camera frame. All repetitions in each step enter its mean equally.
        data=zeros(h.width,h.height,count);
        for j=1:count
            index=first+j-1; n=source.frame_counts(index); total=zeros(h.width,h.height);
            batch=hhg_analysis_batch_size(h.width,h.height);
            for start=1:batch:n
                frames=h5read(source.paths{index},'/images',[1 1 start],[h.width h.height min(batch,n-start+1)]);
                total=total+sum(double(frames),3);
            end
            data(:,:,j)=total/n;
        end
    end
else
    data=h.data(:,:,first:first+count-1);
end
if isappdata(fig,'hhg_hdf5_source')&&isappdata(fig,'hhg_apply_background')&&getappdata(fig,'hhg_apply_background')
    % Original ShowScanGUI arithmetic on this derived copy: O = O - 0.95*bg;
    % O(O<0) = 0. Raw uint16 frames saturate at 0 exactly as the original;
    % step means stay double, so their background is subtracted in double.
    bg=getappdata(fig,'hhg_background'); bg=bg.pixels;
    if ~isinteger(data), bg=double(bg); end
    data=data-bg; data(data<0)=0;
end
end
