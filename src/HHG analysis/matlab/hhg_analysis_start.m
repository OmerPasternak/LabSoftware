function fig = hhg_analysis_start(inputPath,action)
%HHG_ANALYSIS_START Put the analysis on this session's path and open ShowScanGUI.
% ShowScanGUI sets up its own HDF5 loaders and menus (hhg_analysis_wire), so a
% script section that runs ShowScanGUI opens the same working window.
% Optional: inputPath loads a completed HDF5 file; action runs a menu workflow.
root = fileparts(mfilename('fullpath'));
addpath(root, fullfile(root,'active'));
fig = ShowScanGUI;
figure(fig);
if nargin>=1&&~isempty(inputPath), hhg_analysis_load_hdf5(fig,inputPath); end
if nargin>=2&&~isempty(action), hhg_analysis_workflow(fig,action); end
end
