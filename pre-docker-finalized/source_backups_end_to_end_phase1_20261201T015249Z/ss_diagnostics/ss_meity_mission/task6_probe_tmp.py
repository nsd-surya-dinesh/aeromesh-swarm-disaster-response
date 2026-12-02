import sys,hashlib
sys.path.insert(0,'/home/surya/pushpak_native/ss_diagnostics/ss_meity_mission')
import pipeline
p='/home/surya/pushpak_native/final_evidence/ss_roi8live_20261125T175722Z/adapter/live/detections/uav1_frame87_73697e81174f.raw'
data=open(p,'rb').read()
markers,img=pipeline.detect(data,'bgr8',640,480)
print('bytes',len(data),'sha',hashlib.sha256(data).hexdigest(),'markers',markers[:3])
