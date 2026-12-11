## Step 4: Sqlite extraction of model data
### The nc2sqlite tool
Similarly to [grib2sqlite](https://github.com/destination-earth-digital-twins/grib2sqlite) utility, this Python tool extracts SURFEX output variables from single-point OFFLINE runs or gridded 2D OFFLINE runs into FCTABLES suitable for HarPoint / [oper-harp-verif](https://github.com/harphub/oper-harp-verif), or other verification software that reads observations and simulation data from SQLite files. The tool needs a dictionary mapping SURFEX variable names to observation variable names (those present in the OBSTABLES files). For oper-harp-verif, these observation variable names must also be defined in `set_params.R`.

```
usage: nc2sqlite.py [-h] -p PARAM_DICT -sl STATION_LIST -st STATION -o OUTPUT -m EXPERIMENT_NAME [--common_fctable] ncdir

Convert point NetCDF SURFEX output to SQLite.
The script will create a EXPERIMENT_NAME folder in the OUTPUT path,
which will be populated with monthly FCTABLES for every variable
in the PARAM_LIST, stored in YYYY/MM subfolders

positional arguments:
  ncdir                 Directory containing NetCDF files

options:
  -h, --help            show this help message and exit
  -p PARAM_DICT, --param_list PARAM_DICT
                        Path to param_dict.json
  -sl STATION_LIST, --station_list STATION_LIST
                        Path to station_list_default.csv
  -st STATION, --station STATION
                        Station ID
  -o OUTPUT PATH, --output OUTPUT PATH
                        Output base directory
  -m EXPERIMENT_NAME, --experiment_name EXPERIMENT_NAME
                        Experiment name
  --common_fctable      Use common fctable directory structure (sqlites/model_data/common_fctables/)
                        instead of station-specific (default: False)
```
### Use of nc2sqlite.py within OSVAS's workflow
For each experiment in `OSVAS_steps.Expnames`, it extracts a selection of variables defined in `$OSVAS/scripts/nc2sqlite/param_dict.json` to FCTABLES files in sqlite format. Make sure that your ICOS Station is included in `$OSVAS/sqlites/station_list_SURFEX.csv` with the same metadata as in the `Station_metadata` block of the YAML file:
``` 
Station_metadata:
  Station_name: Majadas_del_tietar
  SID: 4300000005
  elev: 265.0
  lat: 39.94033
  lon: -5.77465
  vegtype: 19
``` 

### Common fctable directory for cross-station comparison
By setting `Validation_data.common_fctable: true` in the station YAML configuration, FCTABLEs are extracted into a shared directory structure across stations running the same experiment. This directory structure is:


```
sqlites/model_data/common_fctables/{experiment_name}/{yyyy}/{mm}/FCTABLE_{variable_name}_{yyyymm}00.sqlite
```

This allows multiple stations running the same experiment configuration to write to the same FCTABLE files, identified by the station's `SID` field. This is useful for conducting cross-site verification of identical experiment setups across different ICOS stations.

### Extract external model output in the workflow
To include external model output in Step 4, add an optional `Expnames_external` list under `OSVAS_steps` in the station YAML. Each entry defines an experiment `name`, an input `path`, and its `param_list`. NetCDF entries use the `nc2sqlite` JSON parameter mapping and may specify `filename_wildcards`; GRIB entries use a `grib2sqlite` JSON parameter list and specify `gribfilename_wildcards`. The presence of `gribfilename_wildcards` selects `grib2sqlite`; its optional `debug_level` defaults to `2`. Optionally set `station_list` to the CSV of stations to interpolate; when omitted, OSVAS uses `$OSVAS/sqlites/station_list_SURFEX.csv`. Relative paths are resolved from `$OSVAS`.

```yaml
OSVAS_steps:
  Extract_model_sqlites: true
  Expnames_external:
    - name: CY49DT_OFFLINE_dt_2_5_2500x2500
      path: /ec/res4/scratch/aut6432/surfexp/CY49DT_OFFLINE_dt_2_5_2500x2500/archive/2026/08/
      filename_wildcards: an*
      param_list: /path/to/param_dict_2doffline.json
      station_list: /perm/sp3c/deode_project/Deode-Workflow_v24/Deode-Workflow/deode/data/sqlite/station_list_default.csv
        - name: AIBC_ibera
      path: /ec/res4/scratch/esp0754/hm_home/AIBC_ibera_mc90_iasi_gnss_mdk/archive/*/*/*/00/
      gribfilename_wildcards: fc*grib_sfxs
      param_list: /path/to/grib_param_list.json
```

    Step 4 runs `nc2sqlite.py` for NetCDF entries and `python3 -m grib2sqlite` for GRIB entries. `path` may contain directory wildcards, for example `/ec/res4/scratch/aut6432/surfexp/CY49DT_OFFLINE_dt_2_5_2500x2500/archive/*/*/`; `filename_wildcards` or `gribfilename_wildcards` is joined to that path before extraction. Outputs are written under the station FCTABLES directory, or under `common_fctables` when `Validation_data.common_fctable: true`. External experiment names are included in the HARP forecast model list when Step 5 runs.

### Use of nc2sqlite.py outside OSVAS's workflow
The same extraction can still be run manually when it should not be part of the configured workflow. For example, using model output from DEODE's 2D OFFLINE SURFEX daily run over a pan-European domain:

```
python3 scripts/nc2sqlite/nc2sqlite.py -p scripts/nc2sqlite/param_dict_2doffline.json -sl /perm/sp3c/deode_project/Deode-Workflow_v24/Deode-Workflow/deode/data/sqlite/station_list_default.csv -o /perm/sp3c/OSVASgh2/sqlites/DEODE_OFFLINE/ -m CY49DT_OFFLINE_dt_2_5_2500x2500 --filename_wildcards 'an*' /ec/res4/scratch/aut6432/surfexp/CY49DT_OFFLINE_dt_2_5_2500x2500/archive/2026/08/
```

The command searches the specified path recursively for NetCDF filenames starting with `an*`. The DEODE offline setup produces hourly analysed forcing based on the global DT model and conventional observations, stored in paths such as `yyyy/mm/dd/hh/an_relative_humidity_2m.nc` and `an_air_temperature_2m.nc`. Here `param_dict_2doffline.json` maps NetCDF variable names to the FCTABLES names used by HARP:

```
{
    "_comment": "Parameter mapping between SURFEX variable names (left column) in netcdf files and observation variable names",
    "air_temperature_2m":"T2m",
    "relative_humidity_2m":"RH2m"
}
