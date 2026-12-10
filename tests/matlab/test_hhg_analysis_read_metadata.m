function test_hhg_analysis_read_metadata(root,file)
%TEST_HHG_ANALYSIS_READ_METADATA Check the metadata reader on a PCO-path step file.
addpath(fullfile(root,'src','HHG analysis','matlab'));
[attrs,frames]=hhg_analysis_read_metadata(file);
assert(strcmp(attrs.experiment_name,'meta_test'));
assert(numel(frames)==5);
assert(isequal([frames.frame_id],10:14));
assert(isstruct(frames(1).raw_meta));
assert(frames(1).raw_meta.recorderImageNumber==10);
assert(isfield(frames(1).raw_meta,'timestamp'));
[~,part]=hhg_analysis_read_metadata(file,2,2);
assert(numel(part)==2 && isequal([part.frame_id],[11 12]));
disp('HHG_METADATA_READER_CHECKS_PASSED');
end
