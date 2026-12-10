function [attrs, frames] = hhg_analysis_read_metadata(path, first, count)
%HHG_ANALYSIS_READ_METADATA Read root attributes and per-frame JSON metadata.
%   [attrs, frames] = hhg_analysis_read_metadata(path)
%   [attrs, frames] = hhg_analysis_read_metadata(path, first, count)
%
%   path   One schema-2.0 scan-step .h5 file. Read only; the file is never changed.
%   first  First frame to decode, 1-based (MATLAB indexing). Default 1.
%   count  Number of frames to decode. Default: all frames from FIRST on.
%          Use a range for 5000-frame files: decoding is one jsondecode call
%          per frame, so a range keeps it fast. attrs is always complete.
%
%   attrs   Struct with one field per root attribute, values as stored (strings
%           become char; numbers keep their stored units, e.g. exposure_time_s in
%           seconds, positions in mm). Every attribute whose name ends in _json
%           (e.g. acquisition_context_json) is also decoded into the extra
%           field <name>_decoded; the original text field is kept.
%   frames  1-by-N struct array (N = count), frames(k) belongs to image
%           first+k-1, i.e. images(:,:,first+k-1) after h5read in [x y frame]
%           order. Python frame numbers are 0-based; frames(k).frame_id is the
%           camera recorder number, NOT a MATLAB index. Fields are the keys of
%           the stored JSON (frame_id, camera_timestamp, camera_time_str,
%           timestamp_source, host_frame_read_monotonic_ns [ns], exposure_s [s],
%           roi, raw_meta, acquisition_context, ...). Keys that are not valid
%           MATLAB names are converted by jsondecode (e.g. "recorder image
%           number" -> recorderImageNumber). A key missing in some frames is []
%           in the others. JSON null (a missing or non-finite value, never
%           NaN) decodes to [] (or NaN inside numeric arrays).
%           raw_meta is a nested struct holding the SDK per-frame metadata.
%
%   Example
%       [attrs, frames] = hhg_analysis_read_metadata('step_0003.h5', 1, 100);
%       ids = [frames.frame_id];
%       raw = frames(1).raw_meta;
arguments
    path (1,1) string
    first (1,1) double {mustBeInteger, mustBePositive} = 1
    count (1,1) double {mustBeNonnegative} = Inf  % Inf = to the end
end
path = char(path);
assert(isfile(path), 'HHG:Metadata', 'File not found: %s', path);

% Root attributes.
info = h5info(path);
attrs = struct();
for k = 1:numel(info.Attributes)
    name = matlab.lang.makeValidName(info.Attributes(k).Name);
    value = info.Attributes(k).Value;
    if iscell(value) && isscalar(value), value = value{1}; end
    if isstring(value), value = char(join(value, newline)); end
    attrs.(name) = value;
    if endsWith(info.Attributes(k).Name, '_json') && ischar(value)
        try
            attrs.([name '_decoded']) = jsondecode(value);
        catch err
            warning('HHG:Metadata', 'Attribute %s is not valid JSON: %s', name, err.message);
        end
    end
end

% Per-frame JSON records.
if nargout < 2, frames = []; return; end
total = prod(h5info(path, '/frame_metadata/json').Dataspace.Size);
assert(first <= max(total, 1), 'HHG:Frames', 'first=%d is beyond the %d metadata records.', first, total);
count = min(count, total - first + 1);
frames = struct([]);
if count < 1, return; end
records = h5read(path, '/frame_metadata/json', first, count);
records = cellstr(string(records));
decoded = cell(1, count);
names = {};
for k = 1:count
    decoded{k} = jsondecode(records{k});
    names = union(names, fieldnames(decoded{k}), 'stable');
end
% Records may carry different fields; fill the gaps with [] so they concatenate.
frames = repmat(cell2struct(cell(numel(names), 1), names, 1), 1, count);
for k = 1:count
    for j = 1:numel(names)
        if isfield(decoded{k}, names{j}), frames(k).(names{j}) = decoded{k}.(names{j}); end
    end
end
end
